from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from backend_coffee_api.services.reservas import planificar_asignacion_fefo
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection, connections, close_old_connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from backend_coffee_api.models import TurnoCaja, VentaCaja, Preparacion, DetallePedidoExtra
from backend_coffee_api.services.consumos import ErrorConsumo, consumir_inventario_preparacion
from rest_framework.test import APIClient
from backend_coffee_api.services.cancelaciones import solicitar_cancelacion_parcial, resolver_cancelacion_parcial
from backend_coffee_api.models import Categoria, Producto, Pedido, DetallePedido, Ingrediente, RecetaProducto, LoteInventario, MovimientoInventario, ReservaInventario, DetalleReservaInventario
from backend_coffee_api.services.recetas import crear_snapshot_receta
from backend_coffee_api.services.inventario import registrar_entrada
from backend_coffee_api.services.reservas import ErrorReserva, reservar_inventario_pedido, consultar_disponibilidad_ingrediente, confirmar_reserva, liberar_reserva
from backend_coffee_api.models import SolicitudCancelacionPedido
from backend_coffee_api.services.cancelaciones import ErrorCancelacion, solicitar_cancelacion_total, resolver_cancelacion_total
from backend_coffee_api.models import Entrega
from backend_coffee_api.serializers import PedidoSerializer, PedidoCocinaSerializer, PedidoEntregaSerializer, DetalleReservaInventarioSerializer
from uuid import uuid4
from django.db import IntegrityError
from django.db.models.deletion import ProtectedError
from backend_coffee_api.models import ReasignacionReservaInventario, DetalleReasignacionReserva
from backend_coffee_api.models import Ingrediente
from backend_coffee_api.services.inventario import ErrorInventario, obtener_cantidad_comprometida_lote, validar_existencia_no_comprometida
from backend_coffee_api.services.reservas import obtener_lotes_bloqueados, validar_reserva_sin_movimientos
from backend_coffee_api.services.reasignaciones import ErrorReasignacion, reasignar_lotes_vencidos
from backend_coffee_api.models import IncidenciaPreparacion
from backend_coffee_api.services.incidencias import ErrorIncidencia, reportar_incidencia_preparacion
from backend_coffee_api.services.incidencias import resolver_incidencia_continuar
from datetime import timedelta
from backend_coffee_api.models import RepeticionPreparacion
from backend_coffee_api.serializers import MovimientoInventarioSerializer
from backend_coffee_api.services.inventario import registrar_movimiento
from backend_coffee_api.services.repeticiones import ErrorRepeticion, autorizar_repeticion, iniciar_repeticion
from backend_coffee_api.services.repeticiones import finalizar_repeticion, obtener_estado_operativo_preparacion
from backend_coffee_api.services.repeticiones import reportar_incidencia_repeticion, obtener_cadena_repeticiones
from backend_coffee_api.services.repeticiones import validar_repeticiones_canceladas
from backend_coffee_api.services.incidencias import registrar_resolucion_incidencia
from backend_coffee_api.services.incidencias import registrar_resolucion_incidencia
from backend_coffee_api.serializers import PreparacionSerializer

@override_settings(ALLOWED_HOSTS=['testserver'])
class ReservasConcurrenciaTests(TransactionTestCase):

    CERO = Decimal('0.000')

    URL_MOVIMIENTOS = '/api/inventario/movimientos/'

    def setUp(self):

        self.assertEqual(
            connection.vendor,
            'mysql',
            'Estas pruebas requieren MySQL.'
        )

        with connection.cursor() as cursor:

            cursor.execute('SELECT DATABASE()')

            self.assertEqual(
                cursor.fetchone()[0],
                'test_backend_coffee_db',
                'Las pruebas requieren la base de datos temporal.'
            )

        User = get_user_model()

        self.administrador = User.objects.create_user(
            username='admin_concurrencia_reservas',
            password='PruebaTemporal123!',
            is_staff=True
        )

        grupo, _ = Group.objects.get_or_create(
            name='admin'
        )

        self.administrador.groups.add(grupo)

        self.categoria = Categoria.objects.create(
            nombre='Categoria de prueba',
            activo=True
        )

        self.producto = Producto.objects.create(
            categoria=self.categoria,
            nombre='Producto de prueba',
            precio=Decimal('50.00'),
            disponible=True
        )

        self.ingrediente = Ingrediente.objects.create(
            nombre='Ingrediente de prueba',
            unidad='g',
            activo=True,
            stock_minimo=Decimal('10.000')
        )

        RecetaProducto.objects.create(
            producto=self.producto,
            ingrediente=self.ingrediente,
            cantidad=Decimal('80.000')
        )

        hoy = timezone.localdate()

        self.lote, self.movimiento_entrada = registrar_entrada(
            usuario=self.administrador,
            ingrediente_id=self.ingrediente.pk,
            codigo='CONCURRENCIA-001',
            cantidad=Decimal('100.000'),
            unidad='g',
            motivo='Entrada inicial de prueba',
            fecha_recepcion=hoy,
            fecha_caducidad=hoy+timedelta(days=30)
        )

    # =================================================
    # CREAR PEDIDOS TEMPORALES
    # =================================================

    def crear_pedido(self):

        pedido = Pedido.objects.create(
            cajero=self.administrador,
            total=Decimal('50.00'),
            metodo_pago=Pedido.MetodoPago.TERMINAL,
            pago_confirmado=False,
            efectivo_recibido=None,
            cambio=Decimal('0.00'),
            estado=Pedido.Estado.PENDIENTE
        )

        snapshot = crear_snapshot_receta(
            producto=self.producto,
            variante=None,
            extras=[],
            exigir_completa=True
        )

        DetallePedido.objects.create(
            pedido=pedido,
            producto=self.producto,
            variante=None,
            nombre_producto=self.producto.nombre,
            nombre_variante='',
            precio_base=Decimal('50.00'),
            precio_unitario=Decimal('50.00'),
            cantidad=1,
            subtotal=Decimal('50.00'),
            receta_snapshot=snapshot
        )

        return pedido

    # =================================================
    # EJECUTAR OPERACIONES EN CONEXIONES INDEPENDIENTES
    # =================================================

    def ejecutar_simultaneamente(self, operacion_a, operacion_b):

        barrera = Barrier(2)

        def ejecutar(operacion):

            close_old_connections()

            conexion = connections['default']

            try:

                conexion.ensure_connection()

                with conexion.cursor() as cursor:

                    cursor.execute(
                        'SET SESSION innodb_lock_wait_timeout = 10'
                    )

                    cursor.execute(
                        'SELECT CONNECTION_ID()'
                    )

                    conexion_id = cursor.fetchone()[0]

                barrera.wait(timeout=15)

                resultado = operacion()

                return conexion_id, resultado

            finally:

                conexion.close()

        with ThreadPoolExecutor(max_workers=2) as ejecutor:

            futuro_a = ejecutor.submit(
                ejecutar,
                operacion_a
            )

            futuro_b = ejecutor.submit(
                ejecutar,
                operacion_b
            )

            conexion_a, resultado_a = futuro_a.result(
                timeout=40
            )

            conexion_b, resultado_b = futuro_b.result(
                timeout=40
            )

        self.assertNotEqual(
            conexion_a,
            conexion_b,
            'Las operaciones deben utilizar conexiones independientes.'
        )

        return resultado_a, resultado_b

    # =================================================
    # OPERACIONES PARA LOS HILOS
    # =================================================

    def intentar_reserva(self, pedido_id):

        try:

            reserva, creada = reservar_inventario_pedido(
                pedido_id
            )

            return {
                'resultado': 'ok',
                'reserva_id': reserva.pk,
                'creada': creada,
                'expiracion': reserva.fecha_expiracion
            }

        except ErrorReserva as error:

            return {
                'resultado': 'rechazado',
                'mensaje': str(error)
            }

    def intentar_movimiento(self, tipo, cantidad):

        User = get_user_model()

        administrador = User.objects.get(
            pk=self.administrador.pk
        )

        cliente = APIClient()

        cliente.force_authenticate(
            user=administrador
        )

        respuesta = cliente.post(
            self.URL_MOVIMIENTOS,
            {
                'lote': self.lote.pk,
                'tipo': tipo,
                'cantidad': str(cantidad),
                'unidad': 'g',
                'motivo': 'Movimiento concurrente de prueba'
            },
            format='json'
        )

        if respuesta.status_code in (200, 201):

            return {
                'resultado': 'ok',
                'http': respuesta.status_code
            }

        if respuesta.status_code == 400:

            return {
                'resultado': 'rechazado',
                'http': respuesta.status_code,
                'mensaje': str(respuesta.json())
            }

        raise AssertionError(
            f'HTTP inesperado: {respuesta.status_code}. '
            f'Respuesta: {respuesta.content.decode()[:1000]}'
        )

    def intentar_liberacion(self, pedido_id):

        try:

            reserva, modificada = liberar_reserva(
                pedido_id,
                'Pago descartado durante prueba',
                pago_descartado=True
            )

            return {
                'resultado': 'ok',
                'reserva_id': reserva.pk,
                'modificada': modificada
            }

        except ErrorReserva as error:

            return {
                'resultado': 'rechazado',
                'mensaje': str(error)
            }

    def intentar_confirmacion(self, pedido_id):

        try:

            with transaction.atomic():

                pedido = Pedido.objects.select_for_update().get(
                    pk=pedido_id
                )

                pedido.pago_confirmado = True

                pedido.save(
                    update_fields=[
                        'pago_confirmado',
                        'update'
                    ]
                )

                reserva, modificada = confirmar_reserva(
                    pedido_id
                )

                return {
                    'resultado': 'ok',
                    'reserva_id': reserva.pk,
                    'modificada': modificada
                }

        except ErrorReserva as error:

            return {
                'resultado': 'rechazado',
                'mensaje': str(error)
            }

    # =================================================
    # VALIDACIONES DE INTEGRIDAD
    # =================================================

    def verificar_inventario(
        self,
        fisica,
        reservada,
        disponible
    ):

        self.lote.refresh_from_db()

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        self.assertEqual(
            self.lote.existencia,
            Decimal(str(fisica))
        )

        self.assertEqual(
            datos['existencia_fisica'],
            Decimal(str(fisica))
        )

        self.assertEqual(
            datos['existencia_reservada'],
            Decimal(str(reservada))
        )

        self.assertEqual(
            datos['existencia_disponible'],
            Decimal(str(disponible))
        )

        comprometido = sum(
            (
                asignacion.cantidad_pendiente
                for asignacion in (
                    DetalleReservaInventario.objects.filter(
                        lote_id=self.lote.pk
                    )
                )
            ),
            self.CERO
        )

        self.assertLessEqual(
            comprometido,
            self.lote.existencia
        )

        self.assertEqual(
            comprometido,
            Decimal(str(reservada))
        )

        self.assertGreaterEqual(
            self.lote.existencia,
            self.CERO
        )

        for reserva in ReservaInventario.objects.all():

            if reserva.es_terminal:

                for asignacion in reserva.detalles.all():

                    self.assertEqual(
                        asignacion.cantidad_pendiente,
                        self.CERO
                    )

    def verificar_un_solo_exito(self, resultado_a, resultado_b):

        self.assertCountEqual(
            [
                resultado_a['resultado'],
                resultado_b['resultado']
            ],
            [
                'ok',
                'rechazado'
            ]
        )

    # =================================================
    # D5-113: CONEXIONES INDEPENDIENTES
    # =================================================

    def test_D5_113_conexiones_independientes(self):

        def consultar_conexion():

            with connections['default'].cursor() as cursor:

                cursor.execute(
                    'SELECT CONNECTION_ID()'
                )

                return cursor.fetchone()[0]

        conexion_a, conexion_b = self.ejecutar_simultaneamente(
            consultar_conexion,
            consultar_conexion
        )

        self.assertNotEqual(
            conexion_a,
            conexion_b
        )

        print(
            '\nD5-113: OK. Conexiones MySQL:',
            conexion_a,
            conexion_b
        )

    # =================================================
    # D5-114: DOS RESERVAS DEL MISMO PEDIDO
    # =================================================

    def test_D5_114_reserva_duplicada(self):

        pedido = self.crear_pedido()

        resultado_a, resultado_b = self.ejecutar_simultaneamente(
            lambda: self.intentar_reserva(pedido.pk),
            lambda: self.intentar_reserva(pedido.pk)
        )

        self.assertEqual(
            resultado_a['resultado'],
            'ok'
        )

        self.assertEqual(
            resultado_b['resultado'],
            'ok'
        )

        self.assertEqual(
            resultado_a['reserva_id'],
            resultado_b['reserva_id']
        )

        self.assertCountEqual(
            [
                resultado_a['creada'],
                resultado_b['creada']
            ],
            [
                True,
                False
            ]
        )

        self.assertEqual(
            resultado_a['expiracion'],
            resultado_b['expiracion']
        )

        self.assertEqual(
            ReservaInventario.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            DetalleReservaInventario.objects.count(),
            1
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            1
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD5-114: OK. Una sola reserva creada.')

    # =================================================
    # D5-115: DOS PEDIDOS COMPITIENDO POR INVENTARIO
    # =================================================

    def test_D5_115_reservas_competidoras(self):

        pedido_a = self.crear_pedido()

        pedido_b = self.crear_pedido()

        resultado_a, resultado_b = self.ejecutar_simultaneamente(
            lambda: self.intentar_reserva(pedido_a.pk),
            lambda: self.intentar_reserva(pedido_b.pk)
        )

        self.verificar_un_solo_exito(
            resultado_a,
            resultado_b
        )

        rechazado = (
            resultado_a
            if resultado_a['resultado'] == 'rechazado'
            else resultado_b
        )

        self.assertIn(
            'insuficientes',
            rechazado['mensaje'].casefold()
        )

        self.assertEqual(
            ReservaInventario.objects.count(),
            1
        )

        self.assertEqual(
            DetalleReservaInventario.objects.count(),
            1
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            1
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD5-115: OK. Sin sobreasignacion.')

    # =================================================
    # VALIDAR COMPETENCIA ENTRE RESERVA Y RETIRO
    # =================================================

    def comprobar_reserva_con_retiro(
        self,
        tipo,
        cantidad
    ):

        pedido = self.crear_pedido()

        resultado_reserva, resultado_movimiento = (
            self.ejecutar_simultaneamente(
                lambda: self.intentar_reserva(
                    pedido.pk
                ),
                lambda: self.intentar_movimiento(
                    tipo,
                    cantidad
                )
            )
        )

        self.verificar_un_solo_exito(
            resultado_reserva,
            resultado_movimiento
        )

        if resultado_reserva['resultado'] == 'ok':

            self.assertIn(
                'reservada',
                resultado_movimiento['mensaje'].casefold()
            )

            self.assertEqual(
                ReservaInventario.objects.count(),
                1
            )

            self.assertEqual(
                MovimientoInventario.objects.count(),
                1
            )

            self.verificar_inventario(
                fisica=100,
                reservada=80,
                disponible=20
            )

            print('La reserva obtuvo primero el inventario.')

        else:

            self.assertIn(
                'insuficientes',
                resultado_reserva['mensaje'].casefold()
            )

            self.assertEqual(
                ReservaInventario.objects.count(),
                0
            )

            self.assertEqual(
                DetalleReservaInventario.objects.count(),
                0
            )

            self.assertEqual(
                MovimientoInventario.objects.count(),
                2
            )

            movimiento = MovimientoInventario.objects.exclude(
                pk=self.movimiento_entrada.pk
            ).get()

            self.assertEqual(
                movimiento.tipo,
                tipo
            )

            self.assertEqual(
                movimiento.cantidad,
                Decimal('-30.000')
            )

            self.assertEqual(
                movimiento.existencia_anterior,
                Decimal('100.000')
            )

            self.assertEqual(
                movimiento.existencia_posterior,
                Decimal('70.000')
            )

            self.verificar_inventario(
                fisica=70,
                reservada=0,
                disponible=70
            )

            print('El movimiento obtuvo primero el inventario.')

    # =================================================
    # D5-116: RESERVA Y MERMA SIMULTANEAS
    # =================================================

    def test_D5_116_reserva_con_merma(self):

        self.comprobar_reserva_con_retiro(
            'merma',
            Decimal('30.000')
        )

        print('\nD5-116: OK.')

    # =================================================
    # D5-117: RESERVA Y AJUSTE NEGATIVO SIMULTANEOS
    # =================================================

    def test_D5_117_reserva_con_ajuste(self):

        self.comprobar_reserva_con_retiro(
            'ajuste',
            Decimal('-30.000')
        )

        print('\nD5-117: OK.')

    # =================================================
    # D5-118: LIBERACION Y NUEVA RESERVA
    # =================================================

    def test_D5_118_liberacion_con_nueva_reserva(self):

        pedido_a = self.crear_pedido()

        pedido_b = self.crear_pedido()

        reserva_a, creada = reservar_inventario_pedido(
            pedido_a.pk
        )

        self.assertTrue(creada)

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        resultado_liberacion, resultado_reserva = (
            self.ejecutar_simultaneamente(
                lambda: self.intentar_liberacion(
                    pedido_a.pk
                ),
                lambda: self.intentar_reserva(
                    pedido_b.pk
                )
            )
        )

        self.assertEqual(
            resultado_liberacion['resultado'],
            'ok'
        )

        reserva_a.refresh_from_db()

        self.assertEqual(
            reserva_a.estado,
            ReservaInventario.Estado.LIBERADA
        )

        if resultado_reserva['resultado'] == 'rechazado':

            self.assertIn(
                'insuficientes',
                resultado_reserva['mensaje'].casefold()
            )

            self.verificar_inventario(
                fisica=100,
                reservada=0,
                disponible=100
            )

            resultado_reserva = self.intentar_reserva(
                pedido_b.pk
            )

        self.assertEqual(
            resultado_reserva['resultado'],
            'ok'
        )

        reserva_b = ReservaInventario.objects.get(
            pedido=pedido_b
        )

        self.assertEqual(
            reserva_b.estado,
            ReservaInventario.Estado.PENDIENTE
        )

        self.assertEqual(
            ReservaInventario.objects.count(),
            2
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            1
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD5-118: OK. Mercancia reutilizada correctamente.')

    # =================================================
    # D5-119: CONFIRMACION Y LIBERACION SIMULTANEAS
    # =================================================

    def test_D5_119_confirmacion_con_liberacion(self):

        pedido = self.crear_pedido()

        reserva, creada = reservar_inventario_pedido(
            pedido.pk
        )

        self.assertTrue(creada)

        resultado_confirmacion, resultado_liberacion = (
            self.ejecutar_simultaneamente(
                lambda: self.intentar_confirmacion(
                    pedido.pk
                ),
                lambda: self.intentar_liberacion(
                    pedido.pk
                )
            )
        )

        self.verificar_un_solo_exito(
            resultado_confirmacion,
            resultado_liberacion
        )

        reserva.refresh_from_db()

        pedido.refresh_from_db()

        if resultado_confirmacion['resultado'] == 'ok':

            self.assertEqual(
                reserva.estado,
                ReservaInventario.Estado.CONFIRMADA
            )

            self.assertTrue(
                pedido.pago_confirmado
            )

            self.assertIsNotNone(
                reserva.fecha_confirmacion
            )

            self.assertIsNone(
                reserva.fecha_cierre
            )

            self.assertIn(
                'pedido pagado',
                resultado_liberacion['mensaje'].casefold()
            )

            self.verificar_inventario(
                fisica=100,
                reservada=80,
                disponible=20
            )

            print('La confirmacion obtuvo primero el bloqueo.')

        else:

            self.assertEqual(
                reserva.estado,
                ReservaInventario.Estado.LIBERADA
            )

            self.assertFalse(
                pedido.pago_confirmado
            )

            self.assertIsNotNone(
                reserva.fecha_cierre
            )

            self.assertIsNone(
                reserva.fecha_confirmacion
            )

            self.assertIn(
                'liberada',
                resultado_confirmacion['mensaje'].casefold()
            )

            self.verificar_inventario(
                fisica=100,
                reservada=0,
                disponible=100
            )

            print('La liberacion obtuvo primero el bloqueo.')

        self.assertEqual(
            ReservaInventario.objects.count(),
            1
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            1
        )

        print('\nD5-119: OK. Estado final consistente.')

    # =================================================
    # OBTENER ESTADO PARA COMPROBAR INTEGRIDAD
    # =================================================

    def obtener_estado_integridad(self):

        modelos = [
            Pedido,
            DetallePedido,
            Ingrediente,
            RecetaProducto,
            LoteInventario,
            MovimientoInventario,
            ReservaInventario,
            DetalleReservaInventario
        ]

        return {
            modelo.__name__: list(
                modelo.objects.order_by('pk').values()
            )
            for modelo in modelos
        }

    def crear_ingrediente_adicional(
        self,
        cantidad_receta
    ):

        ingrediente = Ingrediente.objects.create(
            nombre='Ingrediente adicional',
            unidad='ml',
            activo=True,
            stock_minimo=Decimal('10.000')
        )

        RecetaProducto.objects.create(
            producto=self.producto,
            ingrediente=ingrediente,
            cantidad=Decimal(str(cantidad_receta))
        )

        return ingrediente

    def crear_lote_adicional(
        self,
        ingrediente,
        codigo,
        cantidad,
        dias_caducidad
    ):

        hoy = timezone.localdate()

        lote, movimiento = registrar_entrada(
            usuario=self.administrador,
            ingrediente_id=ingrediente.pk,
            codigo=codigo,
            cantidad=Decimal(str(cantidad)),
            unidad=ingrediente.unidad,
            motivo='Entrada adicional de prueba',
            fecha_recepcion=hoy,
            fecha_caducidad=hoy+timedelta(
                days=dias_caducidad
            )
        )

        return lote

    # =================================================
    # D5-120: ROLLBACK DE UNA TRANSACCION EXTERNA
    # =================================================

    def test_D5_120_rollback_externo(self):

        with connection.cursor() as cursor:

            cursor.execute('SELECT DATABASE()')

            self.assertEqual(
                cursor.fetchone()[0],
                'test_backend_coffee_db'
            )

        pedido = self.crear_pedido()

        estado_antes = self.obtener_estado_integridad()

        with self.assertRaisesRegex(
            RuntimeError,
            'Fallo externo simulado'
        ):

            with transaction.atomic():

                reserva, creada = reservar_inventario_pedido(
                    pedido.pk
                )

                self.assertTrue(creada)

                self.assertTrue(
                    ReservaInventario.objects.filter(
                        pk=reserva.pk
                    ).exists()
                )

                self.assertEqual(
                    reserva.detalles.count(),
                    1
                )

                raise RuntimeError(
                    'Fallo externo simulado'
                )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD5-120: OK. Rollback externo completo.')

    # =================================================
    # D5-121: FALLO DESPUES DE GUARDAR ASIGNACIONES
    # =================================================

    def test_D5_121_fallo_creacion_asignaciones(self):

        pedido = self.crear_pedido()

        estado_antes = self.obtener_estado_integridad()

        bulk_create_original = (
            DetalleReservaInventario.objects.bulk_create
        )

        def guardar_y_fallar(*args, **kwargs):

            registros = bulk_create_original(
                *args,
                **kwargs
            )

            self.assertTrue(registros)

            self.assertEqual(
                ReservaInventario.objects.filter(
                    pedido=pedido
                ).count(),
                1
            )

            self.assertEqual(
                DetalleReservaInventario.objects.count(),
                1
            )

            raise RuntimeError(
                'Fallo despues de guardar asignaciones'
            )

        with patch.object(
            DetalleReservaInventario.objects,
            'bulk_create',
            side_effect=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo despues de guardar asignaciones'
            ):

                reservar_inventario_pedido(
                    pedido.pk
                )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        self.assertFalse(
            ReservaInventario.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.assertEqual(
            DetalleReservaInventario.objects.count(),
            0
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        # Comprobar que posteriormente sea posible reservar.

        reserva, creada = reservar_inventario_pedido(
            pedido.pk
        )

        self.assertTrue(creada)

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD5-121: OK. Sin reservas incompletas.')

    # =================================================
    # D5-122: FALLO DURANTE LA LIBERACION
    # =================================================

    def test_D5_122_fallo_liberacion(self):

        pedido = self.crear_pedido()

        reserva, creada = reservar_inventario_pedido(
            pedido.pk
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_integridad()

        bulk_update_original = (
            DetalleReservaInventario.objects.bulk_update
        )

        def actualizar_y_fallar(*args, **kwargs):

            actualizados = bulk_update_original(
                *args,
                **kwargs
            )

            asignacion = reserva.detalles.get()

            self.assertEqual(
                asignacion.cantidad_liberada,
                Decimal('80.000')
            )

            raise RuntimeError(
                'Fallo durante la liberacion'
            )

        with patch.object(
            DetalleReservaInventario.objects,
            'bulk_update',
            side_effect=actualizar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo durante la liberacion'
            ):

                liberar_reserva(
                    pedido.pk,
                    'Pago descartado durante prueba',
                    pago_descartado=True
                )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.PENDIENTE
        )

        self.assertEqual(
            reserva.detalles.get().cantidad_liberada,
            self.CERO
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        # Reintentar la liberacion sin el fallo simulado.

        reserva, modificada = liberar_reserva(
            pedido.pk,
            'Pago descartado durante prueba',
            pago_descartado=True
        )

        self.assertTrue(modificada)

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.LIBERADA
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD5-122: OK. Liberacion revertida correctamente.')

    # =================================================
    # D5-123: FALLO DURANTE LA CONFIRMACION
    # =================================================

    def test_D5_123_fallo_confirmacion(self):

        pedido = self.crear_pedido()

        reserva, creada = reservar_inventario_pedido(
            pedido.pk
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_integridad()

        save_original = ReservaInventario.save

        def confirmar_y_fallar(
            instancia,
            *args,
            **kwargs
        ):

            save_original(
                instancia,
                *args,
                **kwargs
            )

            self.assertEqual(
                ReservaInventario.objects.get(
                    pk=instancia.pk
                ).estado,
                ReservaInventario.Estado.CONFIRMADA
            )

            raise RuntimeError(
                'Fallo durante la confirmacion'
            )

        with patch.object(
            ReservaInventario,
            'save',
            new=confirmar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo durante la confirmacion'
            ):

                with transaction.atomic():

                    Pedido.objects.select_for_update().get(
                        pk=pedido.pk
                    )

                    Pedido.objects.filter(
                        pk=pedido.pk
                    ).update(
                        pago_confirmado=True
                    )

                    confirmar_reserva(
                        pedido.pk
                    )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        pedido.refresh_from_db()

        reserva.refresh_from_db()

        self.assertFalse(
            pedido.pago_confirmado
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.PENDIENTE
        )

        self.assertIsNone(
            reserva.fecha_confirmacion
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD5-123: OK. Pago local y reserva revertidos.')

    # =================================================
    # D5-124: INSUFICIENCIA DE UN SEGUNDO INGREDIENTE
    # =================================================

    def test_D5_124_insuficiencia_multiple(self):

        ingrediente_adicional = (
            self.crear_ingrediente_adicional(
                cantidad_receta=50
            )
        )

        self.crear_lote_adicional(
            ingrediente=ingrediente_adicional,
            codigo='ADICIONAL-INSUFICIENTE',
            cantidad=30,
            dias_caducidad=15
        )

        pedido = self.crear_pedido()

        estado_antes = self.obtener_estado_integridad()

        with self.assertRaisesRegex(
            ErrorReserva,
            'insuficientes'
        ):

            reservar_inventario_pedido(
                pedido.pk
            )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        self.assertEqual(
            ReservaInventario.objects.count(),
            0
        )

        self.assertEqual(
            DetalleReservaInventario.objects.count(),
            0
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        datos_adicional = (
            consultar_disponibilidad_ingrediente(
                ingrediente_adicional.pk
            )
        )

        self.assertEqual(
            datos_adicional['existencia_disponible'],
            Decimal('30.000')
        )

        print('\nD5-124: OK. Sin reservas parciales.')

    # =================================================
    # D5-125: MULTIPLES INGREDIENTES Y DETALLES
    # =================================================

    def test_D5_125_fefo_multiple(self):

        ingrediente_adicional = (
            self.crear_ingrediente_adicional(
                cantidad_receta=15
            )
        )

        lote_temprano = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='FEFO-TEMPRANO',
            cantidad=90,
            dias_caducidad=10
        )

        lote_adicional = self.crear_lote_adicional(
            ingrediente=ingrediente_adicional,
            codigo='SEGUNDO-INGREDIENTE',
            cantidad=100,
            dias_caducidad=20
        )

        pedido = self.crear_pedido()

        detalle_original = pedido.detalles.get()

        detalle_nuevo = DetallePedido.objects.create(
            pedido=pedido,
            producto=self.producto,
            variante=None,
            nombre_producto=self.producto.nombre,
            nombre_variante='',
            precio_base=Decimal('50.00'),
            precio_unitario=Decimal('50.00'),
            cantidad=1,
            subtotal=Decimal('50.00'),
            receta_snapshot=detalle_original.receta_snapshot
        )

        Pedido.objects.filter(
            pk=pedido.pk
        ).update(
            total=Decimal('100.00')
        )

        movimientos_antes = list(
            MovimientoInventario.objects.order_by('pk').values()
        )

        reserva, creada = reservar_inventario_pedido(
            pedido.pk
        )

        self.assertTrue(creada)

        asignaciones = {
            (
                asignacion.detalle_pedido_id,
                asignacion.lote_id
            ): asignacion.cantidad
            for asignacion in reserva.detalles.all()
        }

        esperadas = {
            (
                detalle_original.pk,
                lote_temprano.pk
            ): Decimal('80.000'),

            (
                detalle_original.pk,
                lote_adicional.pk
            ): Decimal('15.000'),

            (
                detalle_nuevo.pk,
                lote_temprano.pk
            ): Decimal('10.000'),

            (
                detalle_nuevo.pk,
                self.lote.pk
            ): Decimal('70.000'),

            (
                detalle_nuevo.pk,
                lote_adicional.pk
            ): Decimal('15.000')
        }

        self.assertEqual(
            asignaciones,
            esperadas
        )

        self.assertEqual(
            reserva.detalles.count(),
            5
        )

        datos_principal = (
            consultar_disponibilidad_ingrediente(
                self.ingrediente.pk
            )
        )

        datos_adicional = (
            consultar_disponibilidad_ingrediente(
                ingrediente_adicional.pk
            )
        )

        self.assertEqual(
            datos_principal['existencia_fisica'],
            Decimal('190.000')
        )

        self.assertEqual(
            datos_principal['existencia_reservada'],
            Decimal('160.000')
        )

        self.assertEqual(
            datos_principal['existencia_disponible'],
            Decimal('30.000')
        )

        self.assertEqual(
            datos_adicional['existencia_fisica'],
            Decimal('100.000')
        )

        self.assertEqual(
            datos_adicional['existencia_reservada'],
            Decimal('30.000')
        )

        self.assertEqual(
            datos_adicional['existencia_disponible'],
            Decimal('70.000')
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects
                .order_by('pk')
                .values()
            ),
            movimientos_antes
        )

        print('\nD5-125: OK. Distribucion FEFO multiple correcta.')

    # =================================================
    # D5-126: UNIDADES HISTORICAS INCONSISTENTES
    # =================================================

    def test_D5_126_unidad_inconsistente(self):

        pedido = self.crear_pedido()

        detalle = pedido.detalles.get()

        snapshot = detalle.receta_snapshot

        snapshot['ingredientes'][0]['unidad'] = 'ml'

        DetallePedido.objects.filter(
            pk=detalle.pk
        ).update(
            receta_snapshot=snapshot
        )

        estado_antes = self.obtener_estado_integridad()

        with self.assertRaisesRegex(
            ErrorReserva,
            'unidad'
        ):

            reservar_inventario_pedido(
                pedido.pk
            )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD5-126: OK. Unidad inconsistente rechazada.')

    # =================================================
    # D5-127: ASIGNACION PERTENECIENTE A OTRO PEDIDO
    # =================================================

    def test_D5_127_asignacion_cruzada(self):

        pedido_a = self.crear_pedido()

        pedido_b = self.crear_pedido()

        reserva, creada = reservar_inventario_pedido(
            pedido_a.pk
        )

        self.assertTrue(creada)

        detalle_b = pedido_b.detalles.get()

        # Inconsistencia provocada exclusivamente para prueba.

        reserva.detalles.update(
            detalle_pedido_id=detalle_b.pk
        )

        estado_antes = self.obtener_estado_integridad()

        with self.assertRaisesRegex(
            ErrorReserva,
            'no pertenece al pedido'
        ):

            liberar_reserva(
                pedido_a.pk,
                'Liberacion de prueba',
                pago_descartado=True
            )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD5-127: OK. Asignacion cruzada detectada.')

    # =================================================
    # D5-128: RESERVA TERMINAL INCONSISTENTE
    # =================================================

    def test_D5_128_reserva_terminal_inconsistente(self):

        pedido_a = self.crear_pedido()

        pedido_b = self.crear_pedido()

        reserva, creada = reservar_inventario_pedido(
            pedido_a.pk
        )

        self.assertTrue(creada)

        # Simular una reserva liberada incorrectamente,
        # conservando sus asignaciones pendientes.

        ReservaInventario.objects.filter(
            pk=reserva.pk
        ).update(
            estado=ReservaInventario.Estado.LIBERADA,
            fecha_cierre=timezone.now(),
            motivo_cierre='Inconsistencia de prueba'
        )

        estado_antes = self.obtener_estado_integridad()

        with self.assertRaisesRegex(
            ErrorReserva,
            'terminal contiene cantidades pendientes'
        ):

            liberar_reserva(
                pedido_a.pk,
                'Inconsistencia de prueba',
                pago_descartado=True
            )

        # El servicio transaccional debe seguir protegiendo
        # los 80 gramos pendientes de la reserva inconsistente.

        with self.assertRaisesRegex(
            ErrorReserva,
            'insuficientes'
        ):

            reservar_inventario_pedido(
                pedido_b.pk
            )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        self.lote.refresh_from_db()

        self.assertEqual(
            self.lote.existencia,
            Decimal('100.000')
        )

        self.assertEqual(
            reserva.detalles.get().cantidad_pendiente,
            Decimal('80.000')
        )

        self.assertFalse(
            ReservaInventario.objects.filter(
                pedido=pedido_b
            ).exists()
        )

        print('\nD5-128: OK. Inventario protegido ante inconsistencia.')


    # =================================================
    # CREAR RESERVA TERMINAL INCONSISTENTE
    # =================================================

    def crear_reserva_terminal_inconsistente(self):

        pedido = self.crear_pedido()

        reserva, creada = reservar_inventario_pedido(
            pedido.pk
        )

        self.assertTrue(creada)

        ReservaInventario.objects.filter(
            pk=reserva.pk
        ).update(
            estado=ReservaInventario.Estado.LIBERADA,
            fecha_cierre=timezone.now(),
            motivo_cierre='Inconsistencia controlada de prueba'
        )

        reserva.refresh_from_db()

        self.assertTrue(reserva.es_terminal)

        self.assertEqual(
            reserva.detalles.get().cantidad_pendiente,
            Decimal('80.000')
        )

        return pedido, reserva

    # =================================================
    # D5-129: CONSISTENCIA ENTRE DISPONIBILIDAD Y FEFO
    # =================================================

    def test_D5_129_disponibilidad_consistente(self):

        pedido, reserva = (
            self.crear_reserva_terminal_inconsistente()
        )

        estado_antes = self.obtener_estado_integridad()

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        self.assertEqual(
            datos['existencia_fisica'],
            Decimal('100.000')
        )

        self.assertEqual(
            datos['existencia_reservada'],
            Decimal('80.000')
        )

        self.assertEqual(
            datos['existencia_reservada_vigente'],
            Decimal('80.000')
        )

        self.assertEqual(
            datos['existencia_disponible'],
            Decimal('20.000')
        )

        plan = planificar_asignacion_fefo(
            self.ingrediente.pk,
            Decimal('20.000')
        )

        self.assertEqual(
            plan['cantidad_asignada'],
            Decimal('20.000')
        )

        with self.assertRaisesRegex(
            ErrorReserva,
            'insuficientes'
        ):

            planificar_asignacion_fefo(
                self.ingrediente.pk,
                Decimal('21.000')
            )

        resultado = self.intentar_movimiento(
            'merma',
            Decimal('21.000')
        )

        self.assertEqual(
            resultado['resultado'],
            'rechazado'
        )

        self.assertIn(
            'reservada',
            resultado['mensaje'].casefold()
        )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        print('\nD5-129: OK. Disponibilidad y FEFO consistentes.')

    # =================================================
    # D5-130: CONSISTENCIA EN LOS ENDPOINTS
    # =================================================

    def test_D5_130_consistencia_endpoints(self):

        pedido, reserva = (
            self.crear_reserva_terminal_inconsistente()
        )

        Ingrediente.objects.filter(
            pk=self.ingrediente.pk
        ).update(
            stock_minimo=Decimal('30.000')
        )

        estado_antes = self.obtener_estado_integridad()

        cliente = APIClient()

        cliente.force_authenticate(
            user=self.administrador
        )

        respuesta = cliente.get(
            '/api/inventario/existencias/'
        )

        self.assertEqual(
            respuesta.status_code,
            200
        )

        ingrediente = next(
            registro
            for registro in respuesta.json()
            if registro['id'] == self.ingrediente.pk
        )

        self.assertEqual(
            Decimal(str(ingrediente['existencia_fisica'])),
            Decimal('100.000')
        )

        self.assertEqual(
            Decimal(str(ingrediente['existencia_reservada'])),
            Decimal('80.000')
        )

        self.assertEqual(
            Decimal(str(ingrediente['existencia_disponible'])),
            Decimal('20.000')
        )

        self.assertTrue(
            ingrediente['stock_bajo']
        )

        respuesta = cliente.get(
            '/api/inventario/lotes/',
            {
                'ingrediente': self.ingrediente.pk
            }
        )

        self.assertEqual(
            respuesta.status_code,
            200
        )

        lote = next(
            registro
            for registro in respuesta.json()['results']
            if registro['id'] == self.lote.pk
        )

        self.assertEqual(
            Decimal(str(lote['existencia_fisica'])),
            Decimal('100.000')
        )

        self.assertEqual(
            Decimal(str(lote['existencia_reservada'])),
            Decimal('80.000')
        )

        self.assertEqual(
            Decimal(str(lote['existencia_disponible'])),
            Decimal('20.000')
        )

        respuesta = cliente.get(
            '/api/inventario/alertas/'
        )

        self.assertEqual(
            respuesta.status_code,
            200
        )

        alerta = next(
            registro
            for registro in respuesta.json()['stock_bajo']
            if registro['ingrediente'] == self.ingrediente.pk
        )

        self.assertEqual(
            Decimal(str(alerta['existencia'])),
            Decimal('20.000')
        )

        self.assertEqual(
            self.obtener_estado_integridad(),
            estado_antes
        )

        print('\nD5-130: OK. Endpoints de inventario consistentes.')

    # =================================================
    # D5-131: RESERVA LIBERADA CORRECTAMENTE
    # =================================================

    def test_D5_131_liberacion_consistente(self):

        pedido = self.crear_pedido()

        reserva, creada = reservar_inventario_pedido(
            pedido.pk
        )

        self.assertTrue(creada)

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        reserva, modificada = liberar_reserva(
            pedido.pk,
            'Pago descartado durante prueba',
            pago_descartado=True
        )

        self.assertTrue(modificada)

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.LIBERADA
        )

        self.assertEqual(
            reserva.detalles.get().cantidad_pendiente,
            self.CERO
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        plan = planificar_asignacion_fefo(
            self.ingrediente.pk,
            Decimal('100.000')
        )

        self.assertEqual(
            plan['cantidad_asignada'],
            Decimal('100.000')
        )

        pedido_nuevo = self.crear_pedido()

        reserva_nueva, creada = reservar_inventario_pedido(
            pedido_nuevo.pk
        )

        self.assertTrue(creada)

        self.assertNotEqual(
            reserva.pk,
            reserva_nueva.pk
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            1
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD5-131: OK. Liberacion normal sin regresiones.')

    # =================================================
    # D.6.1: INTEGRACION DEL POS CON RESERVAS
    # =================================================

    def preparar_pos(self):

        User = get_user_model()

        colaborador = User.objects.create_user(
            username='colaborador_prueba_pos',
            password='PruebaTemporal123!'
        )

        grupo, _ = Group.objects.get_or_create(
            name='colaborador'
        )

        colaborador.groups.add(grupo)

        turno = TurnoCaja.objects.create(
            colaborador=colaborador,
            fondo_inicial=Decimal('1000.00'),
            estado=TurnoCaja.Estado.ABIERTA
        )

        cliente = APIClient()

        cliente.force_authenticate(
            user=colaborador
        )

        return cliente, turno

    def crear_payload_pos(
        self,
        metodo_pago='efectivo',
        cantidad=1,
        efectivo_recibido='100.00'
    ):

        datos = {
            'metodo_pago': metodo_pago,
            'detalles': [
                {
                    'producto': self.producto.pk,
                    'cantidad': cantidad
                }
            ]
        }

        if metodo_pago == 'efectivo':

            datos['efectivo_recibido'] = efectivo_recibido

        return datos

    def obtener_estado_pos(self):

        estado = self.obtener_estado_integridad()

        modelos = [
            TurnoCaja,
            VentaCaja,
            Preparacion,
            DetallePedidoExtra
        ]

        for modelo in modelos:

            estado[modelo.__name__] = list(
                modelo.objects.order_by('pk').values()
            )

        return estado

    def verificar_venta_reservada(
        self,
        respuesta,
        turno,
        metodo_pago
    ):

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido = Pedido.objects.get(
            pk=respuesta.json()['pedido']['id']
        )

        self.assertTrue(
            pedido.pago_confirmado
        )

        self.assertEqual(
            pedido.metodo_pago,
            metodo_pago
        )

        self.assertEqual(
            pedido.total,
            Decimal('50.00')
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PENDIENTE
        )

        detalle = pedido.detalles.get()

        self.assertTrue(
            detalle.receta_snapshot['receta_configurada']
        )

        self.assertEqual(
            detalle.receta_snapshot['version'],
            2
        )

        reserva = ReservaInventario.objects.get(
            pedido=pedido
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CONFIRMADA
        )

        self.assertIsNotNone(
            reserva.fecha_confirmacion
        )

        self.assertIsNone(
            reserva.fecha_cierre
        )

        self.assertEqual(
            reserva.fecha_expiracion-reserva.fecha_inicio,
            timedelta(minutes=10)
        )

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.detalle_pedido_id,
            detalle.pk
        )

        self.assertEqual(
            asignacion.lote_id,
            self.lote.pk
        )

        self.assertEqual(
            asignacion.cantidad,
            Decimal('80.000')
        )

        self.assertEqual(
            asignacion.cantidad_consumida,
            self.CERO
        )

        self.assertEqual(
            asignacion.cantidad_liberada,
            self.CERO
        )

        self.assertEqual(
            asignacion.cantidad_pendiente,
            Decimal('80.000')
        )

        self.assertEqual(
            Preparacion.objects.filter(
                detalle__pedido=pedido
            ).count(),
            1
        )

        preparacion = detalle.preparaciones.get()

        self.assertEqual(
            preparacion.estado,
            Preparacion.Estado.PENDIENTE
        )

        self.assertEqual(
            VentaCaja.objects.filter(
                turno=turno,
                pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            1
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        return pedido, reserva

    # =================================================
    # D6-01: VENTA EN EFECTIVO
    # =================================================

    def test_D6_01_pos_efectivo(self):

        cliente, turno = self.preparar_pos()

        respuesta = cliente.post(
            '/api/pedidos/',
            self.crear_payload_pos(),
            format='json'
        )

        pedido, reserva = self.verificar_venta_reservada(
            respuesta,
            turno,
            'efectivo'
        )

        self.assertEqual(
            pedido.efectivo_recibido,
            Decimal('100.00')
        )

        self.assertEqual(
            pedido.cambio,
            Decimal('50.00')
        )

        print('\nD6-01: OK. Venta en efectivo reservada.')

    # =================================================
    # D6-02: VENTA MEDIANTE TERMINAL
    # =================================================

    def test_D6_02_pos_terminal(self):

        cliente, turno = self.preparar_pos()

        respuesta = cliente.post(
            '/api/pedidos/',
            self.crear_payload_pos(
                metodo_pago='terminal'
            ),
            format='json'
        )

        pedido, reserva = self.verificar_venta_reservada(
            respuesta,
            turno,
            'terminal'
        )

        self.assertIsNone(
            pedido.efectivo_recibido
        )

        self.assertEqual(
            pedido.cambio,
            Decimal('0.00')
        )

        print('\nD6-02: OK. Venta mediante terminal reservada.')

    # =================================================
    # D6-03: INVENTARIO INSUFICIENTE
    # =================================================

    def test_D6_03_pos_inventario_insuficiente(self):

        cliente, turno = self.preparar_pos()

        estado_antes = self.obtener_estado_pos()

        # Cada unidad necesita 80 g.
        # Dos unidades necesitan 160 g.
        # Solamente existen 100 g.

        respuesta = cliente.post(
            '/api/pedidos/',
            self.crear_payload_pos(
                cantidad=2,
                efectivo_recibido='150.00'
            ),
            format='json'
        )

        self.assertEqual(
            respuesta.status_code,
            400,
            respuesta.content.decode()
        )

        self.assertIn(
            'insuficientes',
            str(respuesta.json()).casefold()
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-03: OK. Venta rechazada sin registros parciales.')

    # =================================================
    # D6-04: PRODUCTO SIN RECETA
    # =================================================

    def test_D6_04_pos_receta_incompleta(self):

        cliente, turno = self.preparar_pos()

        RecetaProducto.objects.filter(
            producto=self.producto
        ).delete()

        estado_antes = self.obtener_estado_pos()

        respuesta = cliente.post(
            '/api/pedidos/',
            self.crear_payload_pos(),
            format='json'
        )

        self.assertEqual(
            respuesta.status_code,
            400,
            respuesta.content.decode()
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-04: OK. Producto sin receta rechazado.')

    # =================================================
    # D6-05: EFECTIVO INSUFICIENTE
    # =================================================

    def test_D6_05_pos_efectivo_insuficiente(self):

        cliente, turno = self.preparar_pos()

        estado_antes = self.obtener_estado_pos()

        respuesta = cliente.post(
            '/api/pedidos/',
            self.crear_payload_pos(
                efectivo_recibido='20.00'
            ),
            format='json'
        )

        self.assertEqual(
            respuesta.status_code,
            400
        )

        self.assertIn(
            'efectivo',
            str(respuesta.json()).casefold()
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-05: OK. Efectivo insuficiente rechazado.')

    # =================================================
    # D6-06: FALLO DURANTE LA CONFIRMACION
    # =================================================

    def test_D6_06_pos_rollback_confirmacion(self):

        cliente, turno = self.preparar_pos()

        estado_antes = self.obtener_estado_pos()

        def confirmar_y_fallar(pedido_id):

            reserva, modificada = confirmar_reserva(
                pedido_id
            )

            self.assertTrue(modificada)

            self.assertEqual(
                reserva.estado,
                ReservaInventario.Estado.CONFIRMADA
            )

            self.assertTrue(
                Pedido.objects.get(
                    pk=pedido_id
                ).pago_confirmado
            )

            raise ErrorReserva(
                'Fallo simulado de confirmacion POS'
            )

        with patch(
            'backend_coffee_api.views.pedidos.confirmar_reserva',
            side_effect=confirmar_y_fallar
        ):

            respuesta = cliente.post(
                '/api/pedidos/',
                self.crear_payload_pos(),
                format='json'
            )

        self.assertEqual(
            respuesta.status_code,
            400,
            respuesta.content.decode()
        )

        self.assertIn(
            'Fallo simulado de confirmacion POS',
            str(respuesta.json())
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-06: OK. Rollback completo de la venta.')

    # =================================================
    # D6-07: COMPATIBILIDAD CON PEDIDOS HISTORICOS
    # =================================================

    def test_D6_07_pos_pedido_historico(self):

        cliente, turno = self.preparar_pos()

        pedido_historico = self.crear_pedido()

        Pedido.objects.filter(
            pk=pedido_historico.pk
        ).update(
            pago_confirmado=True,
            estado=Pedido.Estado.ENTREGADO
        )

        pedido_antes = Pedido.objects.filter(
            pk=pedido_historico.pk
        ).values().get()

        detalles_antes = list(
            DetallePedido.objects.filter(
                pedido=pedido_historico
            ).order_by('pk').values()
        )

        self.assertFalse(
            ReservaInventario.objects.filter(
                pedido=pedido_historico
            ).exists()
        )

        respuesta = cliente.post(
            '/api/pedidos/',
            self.crear_payload_pos(),
            format='json'
        )

        pedido_nuevo, reserva = self.verificar_venta_reservada(
            respuesta,
            turno,
            'efectivo'
        )

        self.assertNotEqual(
            pedido_historico.pk,
            pedido_nuevo.pk
        )

        self.assertEqual(
            Pedido.objects.filter(
                pk=pedido_historico.pk
            ).values().get(),
            pedido_antes
        )

        self.assertEqual(
            list(
                DetallePedido.objects.filter(
                    pedido=pedido_historico
                ).order_by('pk').values()
            ),
            detalles_antes
        )

        self.assertFalse(
            ReservaInventario.objects.filter(
                pedido=pedido_historico
            ).exists()
        )

        print('\nD6-07: OK. Pedido historico conservado.')

    # =================================================
    # D6-08: SEGUNDA VENTA CON INVENTARIO COMPROMETIDO
    # =================================================

    def test_D6_08_pos_mercancia_comprometida(self):

        cliente, turno = self.preparar_pos()

        primera_respuesta = cliente.post(
            '/api/pedidos/',
            self.crear_payload_pos(),
            format='json'
        )

        pedido, reserva = self.verificar_venta_reservada(
            primera_respuesta,
            turno,
            'efectivo'
        )

        estado_antes = self.obtener_estado_pos()

        segunda_respuesta = cliente.post(
            '/api/pedidos/',
            self.crear_payload_pos(
                metodo_pago='terminal'
            ),
            format='json'
        )

        self.assertEqual(
            segunda_respuesta.status_code,
            400,
            segunda_respuesta.content.decode()
        )

        self.assertIn(
            'insuficientes',
            str(segunda_respuesta.json()).casefold()
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.assertEqual(
            Pedido.objects.count(),
            1
        )

        self.assertEqual(
            VentaCaja.objects.count(),
            1
        )

        self.assertEqual(
            ReservaInventario.objects.count(),
            1
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD6-08: OK. Sin sobreventa de mercancia reservada.')


    # =================================================
    # D.6.2: PREPARAR DATOS PARA CONSUMO
    # =================================================

    def preparar_consumo(
        self,
        cantidad=1,
        confirmar=True
    ):

        pedido = self.crear_pedido()

        detalle = pedido.detalles.get()

        detalle.cantidad = cantidad

        detalle.subtotal = (
            detalle.precio_unitario*cantidad
        )

        detalle.save(
            update_fields=[
                'cantidad',
                'subtotal'
            ]
        )

        Pedido.objects.filter(
            pk=pedido.pk
        ).update(
            total=detalle.subtotal
        )

        preparaciones = [
            Preparacion.objects.create(
                detalle=detalle,
                numero_unidad=numero
            )
            for numero in range(1, cantidad+1)
        ]

        with transaction.atomic():

            reserva, creada = reservar_inventario_pedido(
                pedido.pk
            )

            self.assertTrue(creada)

            if confirmar:

                Pedido.objects.filter(
                    pk=pedido.pk
                ).update(
                    pago_confirmado=True
                )

                reserva, modificada = confirmar_reserva(
                    pedido.pk
                )

                self.assertTrue(modificada)

        pedido.refresh_from_db()

        reserva.refresh_from_db()

        return pedido, reserva, preparaciones

    # =================================================
    # VALIDAR MOVIMIENTO DE CONSUMO
    # =================================================

    def verificar_movimiento_consumo(
        self,
        movimiento,
        preparacion,
        lote,
        cantidad,
        anterior,
        posterior
    ):

        self.assertEqual(
            movimiento.tipo,
            MovimientoInventario.Tipo.CONSUMO
        )

        self.assertEqual(
            movimiento.preparacion_id,
            preparacion.pk
        )

        self.assertEqual(
            movimiento.lote_id,
            lote.pk
        )

        self.assertEqual(
            movimiento.usuario_id,
            self.administrador.pk
        )

        self.assertEqual(
            movimiento.cantidad,
            -Decimal(str(cantidad))
        )

        self.assertEqual(
            movimiento.existencia_anterior,
            Decimal(str(anterior))
        )

        self.assertEqual(
            movimiento.existencia_posterior,
            Decimal(str(posterior))
        )

    # =================================================
    # D6-09: CONSUMO COMPLETO
    # =================================================

    def test_D6_09_consumo_completo(self):

        pedido, reserva, preparaciones = (
            self.preparar_consumo()
        )

        preparacion = preparaciones[0]

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        movimientos, creado = consumir_inventario_preparacion(
            preparacion.pk,
            self.administrador
        )

        self.assertTrue(creado)

        self.assertEqual(len(movimientos), 1)

        self.verificar_movimiento_consumo(
            movimientos[0],
            preparacion,
            self.lote,
            cantidad=80,
            anterior=100,
            posterior=20
        )

        reserva.refresh_from_db()

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.cantidad_consumida,
            Decimal('80.000')
        )

        self.assertEqual(
            asignacion.cantidad_pendiente,
            self.CERO
        )

        self.assertEqual(
            asignacion.cantidad_liberada,
            self.CERO
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertIsNotNone(reserva.fecha_cierre)

        self.assertEqual(
            MovimientoInventario.objects.count(),
            2
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        # El estado de cocina no cambia todavía.

        preparacion.refresh_from_db()

        self.assertEqual(
            preparacion.estado,
            Preparacion.Estado.PENDIENTE
        )

        print('\nD6-09: OK. Consumo completo y reserva cerrada.')

    # =================================================
    # D6-10: CONSUMO DE DOS UNIDADES INDEPENDIENTES
    # =================================================

    def test_D6_10_consumo_individual(self):

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('30.000')
        )

        pedido, reserva, preparaciones = (
            self.preparar_consumo(cantidad=2)
        )

        self.verificar_inventario(
            fisica=100,
            reservada=60,
            disponible=40
        )

        movimientos, creado = consumir_inventario_preparacion(
            preparaciones[0].pk,
            self.administrador
        )

        self.assertTrue(creado)

        self.assertEqual(len(movimientos), 1)

        self.verificar_movimiento_consumo(
            movimientos[0],
            preparaciones[0],
            self.lote,
            cantidad=30,
            anterior=100,
            posterior=70
        )

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CONFIRMADA
        )

        self.assertEqual(
            reserva.detalles.get().cantidad_pendiente,
            Decimal('30.000')
        )

        self.verificar_inventario(
            fisica=70,
            reservada=30,
            disponible=40
        )

        movimientos, creado = consumir_inventario_preparacion(
            preparaciones[1].pk,
            self.administrador
        )

        self.assertTrue(creado)

        self.verificar_movimiento_consumo(
            movimientos[0],
            preparaciones[1],
            self.lote,
            cantidad=30,
            anterior=70,
            posterior=40
        )

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertEqual(
            reserva.detalles.get().cantidad_consumida,
            Decimal('60.000')
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            3
        )

        print('\nD6-10: OK. Consumo independiente por unidad.')

    # =================================================
    # D6-11: REINTENTOS IDEMPOTENTES
    # =================================================

    def test_D6_11_consumo_idempotente(self):

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('30.000')
        )

        pedido, reserva, preparaciones = (
            self.preparar_consumo(cantidad=2)
        )

        for preparacion in preparaciones:

            movimientos, creado = (
                consumir_inventario_preparacion(
                    preparacion.pk,
                    self.administrador
                )
            )

            self.assertTrue(creado)

            ids_originales = [
                movimiento.pk
                for movimiento in movimientos
            ]

            estado_antes = self.obtener_estado_pos()

            movimientos, creado = (
                consumir_inventario_preparacion(
                    preparacion.pk,
                    self.administrador
                )
            )

            self.assertFalse(creado)

            self.assertEqual(
                [
                    movimiento.pk
                    for movimiento in movimientos
                ],
                ids_originales
            )

            self.assertEqual(
                self.obtener_estado_pos(),
                estado_antes
            )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            3
        )

        print('\nD6-11: OK. Sin consumos duplicados.')

    # =================================================
    # D6-12: CONSUMO FEFO EN MULTIPLES LOTES
    # =================================================

    def test_D6_12_consumo_fefo(self):

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('30.000')
        )

        lote_temprano = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='CONSUMO-FEFO-001',
            cantidad=20,
            dias_caducidad=10
        )

        pedido, reserva, preparaciones = (
            self.preparar_consumo()
        )

        preparacion = preparaciones[0]

        movimientos, creado = consumir_inventario_preparacion(
            preparacion.pk,
            self.administrador
        )

        self.assertTrue(creado)

        self.assertEqual(len(movimientos), 2)

        self.verificar_movimiento_consumo(
            movimientos[0],
            preparacion,
            lote_temprano,
            cantidad=20,
            anterior=20,
            posterior=0
        )

        self.verificar_movimiento_consumo(
            movimientos[1],
            preparacion,
            self.lote,
            cantidad=10,
            anterior=100,
            posterior=90
        )

        lote_temprano.refresh_from_db()

        self.lote.refresh_from_db()

        reserva.refresh_from_db()

        self.assertEqual(
            lote_temprano.existencia,
            self.CERO
        )

        self.assertEqual(
            self.lote.existencia,
            Decimal('90.000')
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        self.assertEqual(
            datos['existencia_fisica'],
            Decimal('90.000')
        )

        self.assertEqual(
            datos['existencia_reservada'],
            self.CERO
        )

        self.assertEqual(
            datos['existencia_disponible'],
            Decimal('90.000')
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            4
        )

        print('\nD6-12: OK. Consumo FEFO en dos lotes.')

    # =================================================
    # D6-13: RESPETAR RECETA HISTORICA
    # =================================================

    def test_D6_13_consumo_receta_historica(self):

        pedido, reserva, preparaciones = (
            self.preparar_consumo()
        )

        detalle = pedido.detalles.get()

        snapshot_original = detalle.receta_snapshot

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('95.000')
        )

        movimientos, creado = consumir_inventario_preparacion(
            preparaciones[0].pk,
            self.administrador
        )

        self.assertTrue(creado)

        self.assertEqual(
            movimientos[0].cantidad,
            Decimal('-80.000')
        )

        detalle.refresh_from_db()

        self.assertEqual(
            detalle.receta_snapshot,
            snapshot_original
        )

        self.assertEqual(
            RecetaProducto.objects.get(
                producto=self.producto
            ).cantidad,
            Decimal('95.000')
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-13: OK. Receta historica respetada.')

    # =================================================
    # D6-14: PEDIDO SIN PAGO O RESERVA SIN CONFIRMAR
    # =================================================

    def test_D6_14_consumo_sin_confirmacion(self):

        pedido, reserva, preparaciones = (
            self.preparar_consumo(confirmar=False)
        )

        estado_antes = self.obtener_estado_pos()

        with self.assertRaisesRegex(
            ErrorConsumo,
            'pago confirmado'
        ):

            consumir_inventario_preparacion(
                preparaciones[0].pk,
                self.administrador
            )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        # Simular un pago local sin confirmar la reserva.

        Pedido.objects.filter(
            pk=pedido.pk
        ).update(
            pago_confirmado=True
        )

        estado_antes = self.obtener_estado_pos()

        with self.assertRaisesRegex(
            ErrorConsumo,
            'reserva no está confirmada'
        ):

            consumir_inventario_preparacion(
                preparaciones[0].pk,
                self.administrador
            )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD6-14: OK. Consumo sin confirmacion rechazado.')

    # =================================================
    # D6-15: LOTE VENCIDO
    # =================================================

    def test_D6_15_consumo_lote_vencido(self):

        pedido, reserva, preparaciones = (
            self.preparar_consumo()
        )

        LoteInventario.objects.filter(
            pk=self.lote.pk
        ).update(
            fecha_caducidad=timezone.localdate()
        )

        estado_antes = self.obtener_estado_pos()

        with self.assertRaisesRegex(
            ErrorConsumo,
            'vencido'
        ):

            consumir_inventario_preparacion(
                preparaciones[0].pk,
                self.administrador
            )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=0
        )

        print('\nD6-15: OK. Lote vencido protegido.')

    # =================================================
    # D6-16: INGREDIENTE DESACTIVADO
    # =================================================

    def test_D6_16_consumo_ingrediente_inactivo(self):

        pedido, reserva, preparaciones = (
            self.preparar_consumo()
        )

        Ingrediente.objects.filter(
            pk=self.ingrediente.pk
        ).update(
            activo=False
        )

        estado_antes = self.obtener_estado_pos()

        with self.assertRaises(ErrorConsumo):

            consumir_inventario_preparacion(
                preparaciones[0].pk,
                self.administrador
            )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=0
        )

        print('\nD6-16: OK. Ingrediente inactivo protegido.')

    # =================================================
    # D6-17: ROLLBACK CON MULTIPLES INGREDIENTES
    # =================================================

    def test_D6_17_consumo_rollback_multiple(self):

        ingrediente_adicional = (
            self.crear_ingrediente_adicional(
                cantidad_receta=15
            )
        )

        lote_adicional = self.crear_lote_adicional(
            ingrediente=ingrediente_adicional,
            codigo='CONSUMO-ADICIONAL-001',
            cantidad=100,
            dias_caducidad=20
        )

        pedido, reserva, preparaciones = (
            self.preparar_consumo()
        )

        preparacion = preparaciones[0]

        estado_antes = self.obtener_estado_pos()

        crear_original = MovimientoInventario.objects.create

        intentos = []

        def crear_movimiento_y_fallar(*args, **kwargs):

            movimiento = crear_original(
                *args,
                **kwargs
            )

            intentos.append(movimiento.pk)

            if len(intentos) == 2:

                raise RuntimeError(
                    'Fallo simulado de consumo multiple'
                )

            return movimiento

        with patch.object(
            MovimientoInventario.objects,
            'create',
            side_effect=crear_movimiento_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado de consumo multiple'
            ):

                consumir_inventario_preparacion(
                    preparacion.pk,
                    self.administrador
                )

        self.assertEqual(len(intentos), 2)

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        # Reintentar sin el fallo provocado.

        movimientos, creado = consumir_inventario_preparacion(
            preparacion.pk,
            self.administrador
        )

        self.assertTrue(creado)

        self.assertEqual(len(movimientos), 2)

        cantidades = {
            movimiento.lote_id: movimiento.cantidad
            for movimiento in movimientos
        }

        self.assertEqual(
            cantidades,
            {
                self.lote.pk: Decimal('-80.000'),
                lote_adicional.pk: Decimal('-15.000')
            }
        )

        reserva.refresh_from_db()

        self.lote.refresh_from_db()

        lote_adicional.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertEqual(
            self.lote.existencia,
            Decimal('20.000')
        )

        self.assertEqual(
            lote_adicional.existencia,
            Decimal('85.000')
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            4
        )

        print('\nD6-17: OK. Rollback completo y reintento exitoso.')

    # =================================================
    # D6-18: PEDIDO HISTORICO SIN RESERVA
    # =================================================

    def test_D6_18_consumo_pedido_historico(self):

        pedido = self.crear_pedido()

        Pedido.objects.filter(
            pk=pedido.pk
        ).update(
            pago_confirmado=True
        )

        preparacion = Preparacion.objects.create(
            detalle=pedido.detalles.get(),
            numero_unidad=1
        )

        estado_antes = self.obtener_estado_pos()

        with self.assertRaises(ErrorConsumo):

            consumir_inventario_preparacion(
                preparacion.pk,
                self.administrador
            )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.assertFalse(
            ReservaInventario.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-18: OK. Sin consumo retroactivo.')

    # =================================================
    # D6-19: CANTIDADES CONSUMIDAS INCONSISTENTES
    # =================================================

    def test_D6_19_consumo_inconsistente(self):

        pedido, reserva, preparaciones = (
            self.preparar_consumo()
        )

        # Provocar una inconsistencia sin crear movimiento.

        reserva.detalles.update(
            cantidad_consumida=Decimal('1.000')
        )

        estado_antes = self.obtener_estado_pos()

        with self.assertRaisesRegex(
            ErrorConsumo,
            'no coincide con los movimientos'
        ):

            consumir_inventario_preparacion(
                preparaciones[0].pk,
                self.administrador
            )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.lote.refresh_from_db()

        self.assertEqual(
            self.lote.existencia,
            Decimal('100.000')
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            1
        )

        print('\nD6-19: OK. Inconsistencia detectada.')

    # =================================================
    # D6-20: CONSUMO CONCURRENTE DE LA MISMA UNIDAD
    # =================================================

    def test_D6_20_consumo_concurrente_misma_unidad(self):

        pedido, reserva, preparaciones = (
            self.preparar_consumo()
        )

        preparacion = preparaciones[0]

        def consumir():

            movimientos, creado = (
                consumir_inventario_preparacion(
                    preparacion.pk,
                    self.administrador
                )
            )

            return (
                [movimiento.pk for movimiento in movimientos],
                creado
            )

        resultado_a, resultado_b = (
            self.ejecutar_simultaneamente(
                consumir,
                consumir
            )
        )

        self.assertEqual(
            resultado_a[0],
            resultado_b[0]
        )

        self.assertCountEqual(
            [
                resultado_a[1],
                resultado_b[1]
            ],
            [
                True,
                False
            ]
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=preparacion
            ).count(),
            1
        )

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-20: OK. Sin consumo duplicado bajo concurrencia.')

    # =================================================
    # D6-21: CONSUMO CONCURRENTE DE DISTINTAS UNIDADES
    # =================================================

    def test_D6_21_consumo_concurrente_distintas_unidades(self):

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('30.000')
        )

        pedido, reserva, preparaciones = (
            self.preparar_consumo(cantidad=2)
        )

        def consumir(preparacion_id):

            movimientos, creado = (
                consumir_inventario_preparacion(
                    preparacion_id,
                    self.administrador
                )
            )

            return (
                [movimiento.pk for movimiento in movimientos],
                creado
            )

        resultado_a, resultado_b = (
            self.ejecutar_simultaneamente(
                lambda: consumir(preparaciones[0].pk),
                lambda: consumir(preparaciones[1].pk)
            )
        )

        self.assertTrue(resultado_a[1])

        self.assertTrue(resultado_b[1])

        self.assertNotEqual(
            resultado_a[0],
            resultado_b[0]
        )

        movimientos = list(
            MovimientoInventario.objects.filter(
                tipo=MovimientoInventario.Tipo.CONSUMO
            ).order_by('pk')
        )

        self.assertEqual(len(movimientos), 2)

        self.assertCountEqual(
            [
                movimiento.preparacion_id
                for movimiento in movimientos
            ],
            [
                preparaciones[0].pk,
                preparaciones[1].pk
            ]
        )

        self.assertEqual(
            movimientos[0].existencia_anterior,
            Decimal('100.000')
        )

        self.assertEqual(
            movimientos[0].existencia_posterior,
            Decimal('70.000')
        )

        self.assertEqual(
            movimientos[1].existencia_anterior,
            Decimal('70.000')
        )

        self.assertEqual(
            movimientos[1].existencia_posterior,
            Decimal('40.000')
        )

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-21: OK. Consumos concurrentes independientes.')

    # =================================================
    # D6-22: RESERVA CONFIRMADA CON PLAZO AGOTADO
    # =================================================

    def test_D6_22_consumo_reserva_confirmada_expirada(self):

        pedido, reserva, preparaciones = (
            self.preparar_consumo()
        )

        ahora = timezone.now()

        ReservaInventario.objects.filter(
            pk=reserva.pk
        ).update(
            fecha_inicio=ahora-timedelta(minutes=20),
            fecha_expiracion=ahora-timedelta(minutes=10)
        )

        reserva.refresh_from_db()

        self.assertTrue(
            reserva.plazo_agotado
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CONFIRMADA
        )

        movimientos, creado = consumir_inventario_preparacion(
            preparaciones[0].pk,
            self.administrador
        )

        self.assertTrue(creado)

        self.assertEqual(len(movimientos), 1)

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-22: OK. Reserva pagada conservada hasta el consumo.')

            # =================================================
    # D.6.3: INTEGRACION CON COCINA
    # =================================================

    def crear_cocinero_prueba(
        self,
        nombre='cocinero_prueba_01'
    ):

        User = get_user_model()

        cocinero = User.objects.create_user(
            username=nombre,
            password='PruebaTemporal123!'
        )

        grupo, _ = Group.objects.get_or_create(
            name='cocinero'
        )

        cocinero.groups.add(grupo)

        return cocinero

    def preparar_pedido_cocina(
        self,
        cantidad=1
    ):

        cliente_pos, turno = self.preparar_pos()

        respuesta = cliente_pos.post(
            '/api/pedidos/',
            self.crear_payload_pos(
                cantidad=cantidad,
                efectivo_recibido='200.00'
            ),
            format='json'
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido = Pedido.objects.get(
            pk=respuesta.json()['pedido']['id']
        )

        self.assertTrue(
            pedido.requiere_reserva_inventario
        )

        self.assertTrue(
            pedido.pago_confirmado
        )

        reserva = ReservaInventario.objects.get(
            pedido=pedido
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CONFIRMADA
        )

        preparaciones = list(
            Preparacion.objects.filter(
                detalle__pedido=pedido
            ).order_by(
                'numero_unidad',
                'pk'
            )
        )

        self.assertEqual(
            len(preparaciones),
            cantidad
        )

        return pedido, reserva, preparaciones

    def ejecutar_accion_cocina(
        self,
        preparacion_id,
        accion,
        usuario
    ):

        cliente = APIClient()

        if usuario is not None:

            cliente.force_authenticate(
                user=usuario
            )

        return cliente.patch(
            f'/api/cocina/preparaciones/{preparacion_id}/',
            {
                'accion': accion
            },
            format='json'
        )

    def verificar_respuesta_cocina(
        self,
        respuesta,
        estado_preparacion,
        estado_pedido
    ):

        self.assertEqual(
            respuesta.status_code,
            200,
            respuesta.content.decode()
        )

        datos = respuesta.json()

        self.assertEqual(
            datos['preparacion']['estado'],
            estado_preparacion
        )

        self.assertEqual(
            datos['pedido']['estado'],
            estado_pedido
        )

        for campo in (
            'total',
            'metodo_pago',
            'efectivo_recibido',
            'cambio'
        ):

            self.assertNotIn(
                campo,
                datos['pedido']
            )

    # =================================================
    # D6-23: INICIAR PREPARACION CON CONSUMO
    # =================================================

    def test_D6_23_cocina_inicio_consumo(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        preparacion = preparaciones[0]

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            cocinero
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.PREPARACION,
            Pedido.Estado.PREPARACION
        )

        preparacion.refresh_from_db()

        pedido.refresh_from_db()

        reserva.refresh_from_db()

        self.assertEqual(
            preparacion.responsable_id,
            cocinero.pk
        )

        self.assertIsNotNone(
            preparacion.fecha_inicio
        )

        self.assertIsNone(
            preparacion.fecha_fin
        )

        movimiento = MovimientoInventario.objects.get(
            preparacion=preparacion
        )

        self.assertEqual(
            movimiento.tipo,
            MovimientoInventario.Tipo.CONSUMO
        )

        self.assertEqual(
            movimiento.usuario_id,
            cocinero.pk
        )

        self.assertEqual(
            movimiento.cantidad,
            Decimal('-80.000')
        )

        self.assertEqual(
            movimiento.existencia_anterior,
            Decimal('100.000')
        )

        self.assertEqual(
            movimiento.existencia_posterior,
            Decimal('20.000')
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        estado_inventario = (
            self.obtener_estado_integridad()
        )

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'finalizar',
            cocinero
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.LISTO,
            Pedido.Estado.LISTO
        )

        estado_final = self.obtener_estado_integridad()

        # El estado del pedido cambia al finalizar,
        # pero el inventario permanece intacto.

        estado_inventario.pop('Pedido')

        estado_final.pop('Pedido')

        self.assertEqual(
            estado_final,
            estado_inventario
        )

        preparacion.refresh_from_db()

        self.assertIsNotNone(
            preparacion.fecha_fin
        )

        print('\nD6-23: OK. Inicio con consumo y finalizacion sin descuento adicional.')

    # =================================================
    # D6-24: CONSUMO INDEPENDIENTE POR UNIDAD
    # =================================================

    def test_D6_24_cocina_consumo_individual(self):

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('30.000')
        )

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        self.verificar_inventario(
            fisica=100,
            reservada=60,
            disponible=40
        )

        respuesta = self.ejecutar_accion_cocina(
            primera.pk,
            'iniciar',
            cocinero
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.PREPARACION,
            Pedido.Estado.PREPARACION
        )

        segunda.refresh_from_db()

        self.assertEqual(
            segunda.estado,
            Preparacion.Estado.PENDIENTE
        )

        self.verificar_inventario(
            fisica=70,
            reservada=30,
            disponible=40
        )

        respuesta = self.ejecutar_accion_cocina(
            primera.pk,
            'finalizar',
            cocinero
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.LISTO,
            Pedido.Estado.PREPARACION
        )

        self.verificar_inventario(
            fisica=70,
            reservada=30,
            disponible=40
        )

        respuesta = self.ejecutar_accion_cocina(
            segunda.pk,
            'iniciar',
            cocinero
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.PREPARACION,
            Pedido.Estado.PREPARACION
        )

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        respuesta = self.ejecutar_accion_cocina(
            segunda.pk,
            'finalizar',
            cocinero
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.LISTO,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                tipo=MovimientoInventario.Tipo.CONSUMO
            ).count(),
            2
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-24: OK. Consumo independiente por unidad.')

    # =================================================
    # D6-25: IDEMPOTENCIA Y RESPONSABLE
    # =================================================

    def test_D6_25_cocina_reintentos(self):

        cocinero = self.crear_cocinero_prueba()

        otro_cocinero = self.crear_cocinero_prueba(
            nombre='cocinero_prueba_02'
        )

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        preparacion = preparaciones[0]

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            200,
            respuesta.content.decode()
        )

        estado_antes = self.obtener_estado_pos()

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            200
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        for accion in ('iniciar', 'finalizar'):

            respuesta = self.ejecutar_accion_cocina(
                preparacion.pk,
                accion,
                otro_cocinero
            )

            self.assertEqual(
                respuesta.status_code,
                403
            )

            self.assertEqual(
                self.obtener_estado_pos(),
                estado_antes
            )

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'finalizar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            200
        )

        estado_final = self.obtener_estado_pos()

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'finalizar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            200
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_final
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=preparacion
            ).count(),
            1
        )

        print('\nD6-25: OK. Sin duplicados ni cambios de responsable.')

    # =================================================
    # D6-26: LOTE VENCIDO
    # =================================================

    def test_D6_26_cocina_lote_vencido(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        preparacion = preparaciones[0]

        LoteInventario.objects.filter(
            pk=self.lote.pk
        ).update(
            fecha_caducidad=timezone.localdate()
        )

        estado_antes = self.obtener_estado_pos()

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertIn(
            'vencido',
            str(respuesta.json()).casefold()
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        preparacion.refresh_from_db()

        self.assertEqual(
            preparacion.estado,
            Preparacion.Estado.PENDIENTE
        )

        self.assertIsNone(
            preparacion.fecha_inicio
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=0
        )

        print('\nD6-26: OK. Preparacion bloqueada por caducidad.')

    # =================================================
    # D6-27: ROLLBACK DE INVENTARIO Y COCINA
    # =================================================

    def test_D6_27_cocina_rollback(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        preparacion = preparaciones[0]

        estado_antes = self.obtener_estado_pos()

        save_original = Preparacion.save

        def guardar_y_fallar(
            instancia,
            *args,
            **kwargs
        ):

            save_original(
                instancia,
                *args,
                **kwargs
            )

            if instancia.pk == preparacion.pk:

                self.assertTrue(
                    MovimientoInventario.objects.filter(
                        preparacion=instancia,
                        tipo=MovimientoInventario.Tipo.CONSUMO
                    ).exists()
                )

                self.assertEqual(
                    Preparacion.objects.get(
                        pk=instancia.pk
                    ).estado,
                    Preparacion.Estado.PREPARACION
                )

                raise ErrorConsumo(
                    'Fallo simulado al iniciar preparacion'
                )

        with patch.object(
            Preparacion,
            'save',
            new=guardar_y_fallar
        ):

            respuesta = self.ejecutar_accion_cocina(
                preparacion.pk,
                'iniciar',
                cocinero
            )

        self.assertEqual(
            respuesta.status_code,
            409
        )

        self.assertIn(
            'Fallo simulado',
            str(respuesta.json())
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        # Reintentar sin provocar la excepcion.

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            200,
            respuesta.content.decode()
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-27: OK. Rollback de consumo y estado de cocina.')

    # =================================================
    # D6-28: PEDIDO HISTORICO
    # =================================================

    def test_D6_28_cocina_pedido_historico(self):

        cocinero = self.crear_cocinero_prueba()

        pedido = self.crear_pedido()

        Pedido.objects.filter(
            pk=pedido.pk
        ).update(
            pago_confirmado=True,
            requiere_reserva_inventario=False
        )

        preparacion = Preparacion.objects.create(
            detalle=pedido.detalles.get(),
            numero_unidad=1
        )

        estado_antes = self.obtener_estado_integridad()

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            cocinero
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.PREPARACION,
            Pedido.Estado.PREPARACION
        )

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'finalizar',
            cocinero
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.LISTO,
            Pedido.Estado.LISTO
        )

        estado_final = self.obtener_estado_integridad()

        estado_antes.pop('Pedido')

        estado_final.pop('Pedido')

        self.assertEqual(
            estado_antes,
            estado_final
        )

        self.assertFalse(
            ReservaInventario.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.assertFalse(
            MovimientoInventario.objects.filter(
                preparacion=preparacion
            ).exists()
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-28: OK. Pedido historico sin consumo retroactivo.')

    # =================================================
    # D6-29: PEDIDO NUEVO SIN RESERVA
    # =================================================

    def test_D6_29_cocina_reserva_faltante(self):

        cocinero = self.crear_cocinero_prueba()

        pedido = self.crear_pedido()

        Pedido.objects.filter(
            pk=pedido.pk
        ).update(
            pago_confirmado=True,
            requiere_reserva_inventario=True
        )

        preparacion = Preparacion.objects.create(
            detalle=pedido.detalles.get(),
            numero_unidad=1
        )

        estado_antes = self.obtener_estado_pos()

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertIn(
            'reserva',
            str(respuesta.json()).casefold()
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-29: OK. Pedido nuevo sin reserva rechazado.')

    # =================================================
    # D6-30: PERMISOS Y ACCIONES INVALIDAS
    # =================================================

    def test_D6_30_cocina_validaciones(self):

        cocinero = self.crear_cocinero_prueba()

        User = get_user_model()

        usuario_sin_rol = User.objects.create_user(
            username='usuario_sin_rol_cocina',
            password='PruebaTemporal123!'
        )

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        preparacion = preparaciones[0]

        estado_antes = self.obtener_estado_pos()

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            None
        )

        self.assertIn(
            respuesta.status_code,
            (401, 403)
        )

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            usuario_sin_rol
        )

        self.assertEqual(
            respuesta.status_code,
            403
        )

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'accion_invalida',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            400
        )

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'finalizar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            409
        )

        id_inexistente = (
            Preparacion.objects.order_by('-pk')
            .first().pk+1
        )

        respuesta = self.ejecutar_accion_cocina(
            id_inexistente,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            404
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        Pedido.objects.filter(
            pk=pedido.pk
        ).update(
            pago_confirmado=False
        )

        estado_sin_pago = self.obtener_estado_pos()

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            409
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_sin_pago
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD6-30: OK. Permisos y validaciones correctos.')

    # =================================================
    # D6-31: INICIO CONCURRENTE DE UNA PREPARACION
    # =================================================

    def test_D6_31_cocina_inicio_concurrente(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        preparacion = preparaciones[0]

        def iniciar():

            User = get_user_model()

            usuario = User.objects.get(
                pk=cocinero.pk
            )

            respuesta = self.ejecutar_accion_cocina(
                preparacion.pk,
                'iniciar',
                usuario
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_a, resultado_b = (
            self.ejecutar_simultaneamente(
                iniciar,
                iniciar
            )
        )

        self.assertEqual(
            resultado_a[0],
            200,
            resultado_a[1]
        )

        self.assertEqual(
            resultado_b[0],
            200,
            resultado_b[1]
        )

        self.assertEqual(
            resultado_a[1]['preparacion']['fecha_inicio'],
            resultado_b[1]['preparacion']['fecha_inicio']
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=preparacion
            ).count(),
            1
        )

        preparacion.refresh_from_db()

        pedido.refresh_from_db()

        self.assertEqual(
            preparacion.estado,
            Preparacion.Estado.PREPARACION
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-31: OK. Inicio concurrente sin duplicados.')

    # =================================================
    # D6-32: INICIO CONCURRENTE DE DOS UNIDADES
    # =================================================

    def test_D6_32_cocina_unidades_concurrentes(self):

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('30.000')
        )

        cocinero_a = self.crear_cocinero_prueba()

        cocinero_b = self.crear_cocinero_prueba(
            nombre='cocinero_prueba_02'
        )

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        def iniciar(preparacion_id, usuario_id):

            User = get_user_model()

            usuario = User.objects.get(
                pk=usuario_id
            )

            respuesta = self.ejecutar_accion_cocina(
                preparacion_id,
                'iniciar',
                usuario
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_a, resultado_b = (
            self.ejecutar_simultaneamente(
                lambda: iniciar(
                    primera.pk,
                    cocinero_a.pk
                ),
                lambda: iniciar(
                    segunda.pk,
                    cocinero_b.pk
                )
            )
        )

        self.assertEqual(
            resultado_a[0],
            200,
            resultado_a[1]
        )

        self.assertEqual(
            resultado_b[0],
            200,
            resultado_b[1]
        )

        primera.refresh_from_db()

        segunda.refresh_from_db()

        reserva.refresh_from_db()

        self.assertEqual(
            primera.responsable_id,
            cocinero_a.pk
        )

        self.assertEqual(
            segunda.responsable_id,
            cocinero_b.pk
        )

        self.assertEqual(
            primera.estado,
            Preparacion.Estado.PREPARACION
        )

        self.assertEqual(
            segunda.estado,
            Preparacion.Estado.PREPARACION
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                tipo=MovimientoInventario.Tipo.CONSUMO
            ).count(),
            2
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        respuesta = self.ejecutar_accion_cocina(
            primera.pk,
            'finalizar',
            cocinero_a
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.LISTO,
            Pedido.Estado.PREPARACION
        )

        respuesta = self.ejecutar_accion_cocina(
            segunda.pk,
            'finalizar',
            cocinero_b
        )

        self.verificar_respuesta_cocina(
            respuesta,
            Preparacion.Estado.LISTO,
            Pedido.Estado.LISTO
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-32: OK. Dos cocineros y consumos independientes.')

    # =================================================
    # D.6.4.1: CANCELACIONES TOTALES
    # =================================================

    def preparar_solicitud_cancelacion(
        self,
        cantidad=1
    ):

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina(
                cantidad=cantidad
            )
        )

        solicitud, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'El cliente solicita cancelar su pedido.'
        )

        self.assertTrue(creada)

        return (
            pedido,
            reserva,
            preparaciones,
            solicitud
        )

    def obtener_estado_cancelaciones(self):

        estado = self.obtener_estado_pos()

        estado['SolicitudCancelacionPedido'] = list(
            SolicitudCancelacionPedido.objects.order_by(
                'pk'
            ).values()
        )

        return estado

    def aprobar_solicitud_cancelacion(
        self,
        solicitud,
        destinos=None
    ):

        return resolver_cancelacion_total(
            solicitud_id=solicitud.pk,
            administrador=self.administrador,
            aprobar=True,
            motivo_resolucion='Cancelación autorizada por administración.',
            destinos=destinos
        )

    def verificar_cancelacion_cerrada(
        self,
        pedido,
        reserva,
        solicitud
    ):

        pedido.refresh_from_db()

        reserva.refresh_from_db()

        solicitud.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.CANCELADO
        )

        # La cancelación no equivale a un reembolso.

        self.assertTrue(
            pedido.pago_confirmado
        )

        self.assertEqual(
            VentaCaja.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertIsNotNone(
            reserva.fecha_cierre
        )

        self.assertEqual(
            solicitud.estado,
            SolicitudCancelacionPedido.Estado.APROBADA
        )

        self.assertEqual(
            solicitud.administrador_id,
            self.administrador.pk
        )

        self.assertIsNotNone(
            solicitud.fecha_resolucion
        )

        self.assertTrue(
            solicitud.resumen_inventario
        )

        for asignacion in reserva.detalles.all():

            self.assertEqual(
                asignacion.cantidad_pendiente,
                self.CERO
            )

            self.assertEqual(
                asignacion.cantidad_consumida
                + asignacion.cantidad_liberada
                + asignacion.cantidad_reasignada,
                asignacion.cantidad
            )

    # =================================================
    # D6-49: SOLICITUD SIN CAMBIOS EN INVENTARIO
    # =================================================

    def test_D6_49_solicitud_cancelacion(self):

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        estado_antes = self.obtener_estado_pos()

        solicitud, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'El cliente cambió de opinión.'
        )

        self.assertTrue(creada)

        self.assertEqual(
            solicitud.estado,
            SolicitudCancelacionPedido.Estado.PENDIENTE
        )

        self.assertEqual(
            solicitud.solicitante_id,
            pedido.cajero_id
        )

        self.assertIsNone(
            solicitud.administrador_id
        )

        self.assertIsNone(
            solicitud.fecha_resolucion
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD6-49: OK. Solicitud registrada sin modificar inventario.')

    # =================================================
    # D6-50: RECHAZAR SOLICITUD
    # =================================================

    def test_D6_50_rechazar_cancelacion(self):

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion()
        )

        estado_antes = self.obtener_estado_pos()

        solicitud, modificada = resolver_cancelacion_total(
            solicitud_id=solicitud.pk,
            administrador=self.administrador,
            aprobar=False,
            motivo_resolucion='No procede la solicitud.'
        )

        self.assertTrue(modificada)

        self.assertEqual(
            solicitud.estado,
            SolicitudCancelacionPedido.Estado.RECHAZADA
        )

        self.assertEqual(
            solicitud.resumen_inventario,
            []
        )

        self.assertIsNotNone(
            solicitud.fecha_resolucion
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        nueva, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'Nueva solicitud con justificación adicional.'
        )

        self.assertTrue(creada)

        self.assertNotEqual(
            solicitud.pk,
            nueva.pk
        )

        self.assertEqual(
            SolicitudCancelacionPedido.objects.filter(
                pedido=pedido
            ).count(),
            2
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD6-50: OK. Rechazo conservado y nueva solicitud permitida.')

    # =================================================
    # D6-51: CANCELACION ANTES DE PREPARAR
    # =================================================

    def test_D6_51_cancelacion_sin_consumo(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion()
        )

        movimientos_antes = list(
            MovimientoInventario.objects.order_by(
                'pk'
            ).values()
        )

        ventas_antes = list(
            VentaCaja.objects.order_by(
                'pk'
            ).values()
        )

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.cantidad_consumida,
            self.CERO
        )

        self.assertEqual(
            asignacion.cantidad_liberada,
            Decimal('80.000')
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by(
                    'pk'
                ).values()
            ),
            movimientos_antes
        )

        self.assertEqual(
            list(
                VentaCaja.objects.order_by(
                    'pk'
                ).values()
            ),
            ventas_antes
        )

        # Una preparación del pedido cancelado
        # no puede comenzar.

        estado_antes = self.obtener_estado_cancelaciones()

        respuesta = self.ejecutar_accion_cocina(
            preparaciones[0].pk,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            409
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        print('\nD6-51: OK. Reserva liberada sin consumir inventario.')

    # =================================================
    # D6-52: CANCELACION CON CONSUMO PARCIAL
    # =================================================

    def test_D6_52_cancelacion_consumo_parcial(self):

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('30.000')
        )

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        respuesta = self.ejecutar_accion_cocina(
            primera.pk,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            200,
            respuesta.content.decode()
        )

        self.verificar_inventario(
            fisica=70,
            reservada=30,
            disponible=40
        )

        estado_antes = self.obtener_estado_cancelaciones()

        # No se puede autorizar sin declarar
        # el destino de la unidad iniciada.

        with self.assertRaises(ErrorCancelacion):

            self.aprobar_solicitud_cancelacion(
                solicitud
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        movimientos_antes = list(
            MovimientoInventario.objects.order_by(
                'pk'
            ).values()
        )

        destinos = {
            str(primera.pk): (
                'Producto no terminado; se desecha.'
            )
        }

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos=destinos
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.cantidad_consumida,
            Decimal('30.000')
        )

        self.assertEqual(
            asignacion.cantidad_liberada,
            Decimal('30.000')
        )

        self.assertEqual(
            solicitud.destinos,
            destinos
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by(
                    'pk'
                ).values()
            ),
            movimientos_antes
        )

        primera.refresh_from_db()

        segunda.refresh_from_db()

        self.assertEqual(
            primera.estado,
            Preparacion.Estado.PREPARACION
        )

        self.assertEqual(
            segunda.estado,
            Preparacion.Estado.PENDIENTE
        )

        self.verificar_inventario(
            fisica=70,
            reservada=0,
            disponible=70
        )

        # El pedido cancelado no puede continuar en cocina.

        for preparacion, accion in (
            (primera, 'finalizar'),
            (segunda, 'iniciar')
        ):

            respuesta = self.ejecutar_accion_cocina(
                preparacion.pk,
                accion,
                cocinero
            )

            self.assertEqual(
                respuesta.status_code,
                409
            )

        print('\nD6-52: OK. Consumo conservado y pendiente liberado.')

    # =================================================
    # D6-53: CANCELACION CON CONSUMO COMPLETO
    # =================================================

    def test_D6_53_cancelacion_consumo_completo(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion()
        )

        preparacion = preparaciones[0]

        for accion in ('iniciar', 'finalizar'):

            respuesta = self.ejecutar_accion_cocina(
                preparacion.pk,
                accion,
                cocinero
            )

            self.assertEqual(
                respuesta.status_code,
                200,
                respuesta.content.decode()
            )

        reserva.refresh_from_db()

        reserva_antes = ReservaInventario.objects.filter(
            pk=reserva.pk
        ).values().get()

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos={
                    str(preparacion.pk): (
                        'Producto terminado no entregado; se desecha.'
                    )
                }
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.assertEqual(
            ReservaInventario.objects.filter(
                pk=reserva.pk
            ).values().get(),
            reserva_antes
        )

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.cantidad_consumida,
            Decimal('80.000')
        )

        self.assertEqual(
            asignacion.cantidad_liberada,
            self.CERO
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            2
        )

        print('\nD6-53: OK. Consumo completo y cierre original conservados.')

    # =================================================
    # D6-54: PERMISOS Y VALIDACIONES
    # =================================================

    def test_D6_54_cancelacion_permisos(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        estado_antes = self.obtener_estado_cancelaciones()

        for usuario in (
            cocinero,
            self.administrador,
            None
        ):

            with self.assertRaises(ErrorCancelacion):

                solicitar_cancelacion_total(
                    pedido.pk,
                    usuario,
                    'Solicitud sin permiso.'
                )

        for motivo in (
            '',
            '   ',
            'x'*256
        ):

            with self.assertRaises(ErrorCancelacion):

                solicitar_cancelacion_total(
                    pedido.pk,
                    pedido.cajero,
                    motivo
                )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        solicitud, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'Solicitud válida.'
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_cancelaciones()

        for usuario in (
            pedido.cajero,
            cocinero,
            None
        ):

            with self.assertRaises(ErrorCancelacion):

                resolver_cancelacion_total(
                    solicitud.pk,
                    usuario,
                    True,
                    'Aprobación sin permiso.'
                )

        with self.assertRaises(ErrorCancelacion):

            resolver_cancelacion_total(
                solicitud.pk,
                self.administrador,
                'true',
                'Decisión inválida.'
            )

        with self.assertRaises(ErrorCancelacion):

            resolver_cancelacion_total(
                solicitud.pk,
                self.administrador,
                True,
                '   '
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        print('\nD6-54: OK. Permisos y motivos protegidos.')

    # =================================================
    # D6-55: PEDIDOS NO CANCELABLES
    # =================================================

    def test_D6_55_cancelacion_pedido_no_permitido(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion()
        )

        for accion in ('iniciar', 'finalizar'):

            respuesta = self.ejecutar_accion_cocina(
                preparaciones[0].pk,
                accion,
                cocinero
            )

            self.assertEqual(
                respuesta.status_code,
                200,
                respuesta.content.decode()
            )

        # Simular una entrega previa dentro de
        # la base de datos temporal de pruebas.

        Pedido.objects.filter(
            pk=pedido.pk
        ).update(
            estado=Pedido.Estado.ENTREGADO
        )

        estado_antes = self.obtener_estado_cancelaciones()

        with self.assertRaises(ErrorCancelacion):

            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos={
                    str(preparaciones[0].pk): 'Destino declarado.'
                }
            )

        with self.assertRaises(ErrorCancelacion):

            solicitar_cancelacion_total(
                pedido.pk,
                pedido.cajero,
                'Pedido entregado.'
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        historico = self.crear_pedido()

        Pedido.objects.filter(
            pk=historico.pk
        ).update(
            cajero_id=pedido.cajero_id,
            pago_confirmado=True,
            requiere_reserva_inventario=False
        )

        estado_antes = self.obtener_estado_cancelaciones()

        with self.assertRaises(ErrorCancelacion):

            solicitar_cancelacion_total(
                historico.pk,
                pedido.cajero,
                'Pedido histórico.'
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        Pedido.objects.filter(
            pk=historico.pk
        ).update(
            requiere_reserva_inventario=True
        )

        estado_antes = self.obtener_estado_cancelaciones()

        with self.assertRaises(ErrorCancelacion):

            solicitar_cancelacion_total(
                historico.pk,
                pedido.cajero,
                'Pedido marcado sin reserva.'
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-55: OK. Pedidos no cancelables protegidos.')

    # =================================================
    # D6-56: REINTENTOS IDEMPOTENTES
    # =================================================

    def test_D6_56_cancelacion_idempotente(self):

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion()
        )

        estado_antes = self.obtener_estado_cancelaciones()

        repetida, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            solicitud.motivo
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            solicitud.pk
        )

        with self.assertRaises(ErrorCancelacion):

            solicitar_cancelacion_total(
                pedido.pk,
                pedido.cajero,
                'Otro motivo para el mismo pedido.'
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud
            )
        )

        self.assertTrue(modificada)

        estado_antes = self.obtener_estado_cancelaciones()

        repetida, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud
            )
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            solicitud.pk
        )

        with self.assertRaises(ErrorCancelacion):

            resolver_cancelacion_total(
                solicitud.pk,
                self.administrador,
                False,
                'Cambiar una aprobación anterior.'
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.assertEqual(
            SolicitudCancelacionPedido.objects.count(),
            1
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-56: OK. Solicitudes y aprobaciones sin duplicados.')

    # =================================================
    # D6-57: ROLLBACK DE CANCELACION
    # =================================================

    def test_D6_57_cancelacion_rollback(self):

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion()
        )

        estado_antes = self.obtener_estado_cancelaciones()

        guardar_original = SolicitudCancelacionPedido.save

        def guardar_y_fallar(instancia, *args, **kwargs):

            guardar_original(
                instancia,
                *args,
                **kwargs
            )

            if (
                instancia.pk == solicitud.pk
                and instancia.estado
                == SolicitudCancelacionPedido.Estado.APROBADA
            ):

                self.assertEqual(
                    Pedido.objects.get(
                        pk=pedido.pk
                    ).estado,
                    Pedido.Estado.CANCELADO
                )

                self.assertEqual(
                    ReservaInventario.objects.get(
                        pk=reserva.pk
                    ).estado,
                    ReservaInventario.Estado.CERRADA
                )

                raise RuntimeError(
                    'Fallo simulado al guardar cancelacion'
                )

        with patch.object(
            SolicitudCancelacionPedido,
            'save',
            new=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado al guardar cancelacion'
            ):

                self.aprobar_solicitud_cancelacion(
                    solicitud
                )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-57: OK. Rollback completo y reintento correcto.')

    # =================================================
    # D6-58: CANCELACION VS INICIO DE PREPARACION
    # =================================================

    def test_D6_58_cancelacion_concurrente_cocina(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion()
        )

        preparacion = preparaciones[0]

        def cancelar():

            try:

                resolucion, modificada = (
                    self.aprobar_solicitud_cancelacion(
                        solicitud
                    )
                )

                return (
                    'aprobada',
                    modificada
                )

            except ErrorCancelacion as error:

                return (
                    'rechazada_operacion',
                    str(error)
                )

        def iniciar():

            User = get_user_model()

            usuario = User.objects.get(
                pk=cocinero.pk
            )

            respuesta = self.ejecutar_accion_cocina(
                preparacion.pk,
                'iniciar',
                usuario
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_cancelacion, resultado_cocina = (
            self.ejecutar_simultaneamente(
                cancelar,
                iniciar
            )
        )

        if resultado_cancelacion[0] == 'aprobada':

            # La cancelación ganó el bloqueo.

            self.assertTrue(
                resultado_cancelacion[1]
            )

            self.assertEqual(
                resultado_cocina[0],
                409
            )

            self.verificar_inventario(
                fisica=100,
                reservada=0,
                disponible=100
            )

            self.assertFalse(
                MovimientoInventario.objects.filter(
                    preparacion=preparacion
                ).exists()
            )

        else:

            # Cocina ganó el bloqueo. Ahora se requiere
            # declarar el destino del producto iniciado.

            self.assertEqual(
                resultado_cocina[0],
                200,
                resultado_cocina[1]
            )

            self.assertIn(
                'destino',
                resultado_cancelacion[1].casefold()
            )

            solicitud.refresh_from_db()

            self.assertEqual(
                solicitud.estado,
                SolicitudCancelacionPedido.Estado.PENDIENTE
            )

            self.verificar_inventario(
                fisica=20,
                reservada=0,
                disponible=20
            )

            solicitud, modificada = (
                self.aprobar_solicitud_cancelacion(
                    solicitud,
                    destinos={
                        str(preparacion.pk): (
                            'Producto iniciado; se desecha.'
                        )
                    }
                )
            )

            self.assertTrue(modificada)

            self.assertEqual(
                MovimientoInventario.objects.filter(
                    preparacion=preparacion
                ).count(),
                1
            )

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        print(
            '\nD6-58: OK. Concurrencia cancelacion y cocina.'
        )

        print(
            'Resultado inicial:',
            resultado_cancelacion[0],
            '| Cocina:',
            resultado_cocina[0]
        )


    # =================================================
    # D.6.4.2.1: CANCELACIONES PARCIALES
    # =================================================

    def preparar_cancelacion_parcial(self, cantidad=2):

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('30.000')
        )

        return self.preparar_pedido_cocina(
            cantidad=cantidad
        )

    def solicitar_parcial_prueba(self, pedido, preparaciones):

        return solicitar_cancelacion_parcial(
            pedido_id=pedido.pk,
            usuario=pedido.cajero,
            motivo='El cliente solicita cancelar algunas unidades.',
            preparaciones=[
                preparacion.pk
                for preparacion in preparaciones
            ]
        )

    def aprobar_parcial_prueba(self, solicitud, destinos=None):

        return resolver_cancelacion_parcial(
            solicitud_id=solicitud.pk,
            administrador=self.administrador,
            aprobar=True,
            motivo_resolucion='Cancelación parcial autorizada.',
            destinos=destinos
        )

    def verificar_accion_cocina_ok(
        self,
        preparacion,
        accion,
        cocinero
    ):

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            accion,
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            200,
            respuesta.content.decode()
        )

        return respuesta

    # =================================================
    # D6-59: CANCELAR UNIDAD PENDIENTE
    # =================================================

    def test_D6_59_cancelacion_parcial_pendiente(self):

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial()
        )

        primera, segunda = preparaciones

        estado_antes = self.obtener_estado_pos()

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        self.assertEqual(
            solicitud.preparaciones_objetivo,
            [segunda.pk]
        )

        self.assertEqual(
            solicitud.importe_articulos,
            Decimal('50.00')
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_antes
        )

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()
        reserva.refresh_from_db()
        primera.refresh_from_db()
        segunda.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PENDIENTE
        )

        self.assertEqual(
            pedido.total,
            Decimal('100.00')
        )

        self.assertTrue(pedido.pago_confirmado)

        self.assertFalse(primera.cancelada)

        self.assertTrue(segunda.cancelada)

        self.assertEqual(
            segunda.estado,
            Preparacion.Estado.PENDIENTE
        )

        self.assertEqual(
            pedido.detalles.get().cantidad,
            2
        )

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.cantidad,
            Decimal('60.000')
        )

        self.assertEqual(
            asignacion.cantidad_liberada,
            Decimal('30.000')
        )

        self.assertEqual(
            asignacion.cantidad_consumida,
            self.CERO
        )

        self.assertEqual(
            asignacion.cantidad_pendiente,
            Decimal('30.000')
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CONFIRMADA
        )

        self.assertEqual(
            solicitud.estado,
            SolicitudCancelacionPedido.Estado.APROBADA
        )

        self.assertEqual(
            solicitud.resumen_inventario[0]['liberada_en_solicitud'],
            '30.000'
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            1
        )

        self.assertEqual(
            VentaCaja.objects.filter(pedido=pedido).count(),
            1
        )

        self.verificar_inventario(
            fisica=100,
            reservada=30,
            disponible=70
        )

        estado_antes = self.obtener_estado_cancelaciones()

        repetida, modificada = self.aprobar_parcial_prueba(
            solicitud
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            solicitud.pk
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        print('\nD6-59: OK. Unidad cancelada sin modificar la venta original.')

    # =================================================
    # D6-60: CANCELAR UNIDAD CON CONSUMO
    # =================================================

    def test_D6_60_cancelacion_parcial_consumida(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial()
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [primera]
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_cancelaciones()

        with self.assertRaises(ErrorCancelacion):

            self.aprobar_parcial_prueba(
                solicitud
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        movimientos_antes = list(
            MovimientoInventario.objects.order_by('pk').values()
        )

        destinos = {
            str(primera.pk): 'Bebida iniciada; se desecha.'
        }

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud,
            destinos=destinos
        )

        self.assertTrue(modificada)

        primera.refresh_from_db()
        segunda.refresh_from_db()
        pedido.refresh_from_db()

        self.assertTrue(primera.cancelada)

        self.assertFalse(segunda.cancelada)

        self.assertEqual(
            primera.estado,
            Preparacion.Estado.PREPARACION
        )

        self.assertEqual(
            primera.responsable_id,
            cocinero.pk
        )

        self.assertIsNotNone(primera.fecha_inicio)

        self.assertEqual(
            solicitud.destinos,
            destinos
        )

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.cantidad_consumida,
            Decimal('30.000')
        )

        self.assertEqual(
            asignacion.cantidad_liberada,
            self.CERO
        )

        self.assertEqual(
            asignacion.cantidad_pendiente,
            Decimal('30.000')
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by('pk').values()
            ),
            movimientos_antes
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PENDIENTE
        )

        self.verificar_inventario(
            fisica=70,
            reservada=30,
            disponible=40
        )

        estado_antes = self.obtener_estado_cancelaciones()

        for accion in ('iniciar', 'finalizar'):

            respuesta = self.ejecutar_accion_cocina(
                primera.pk,
                accion,
                cocinero
            )

            self.assertEqual(
                respuesta.status_code,
                409
            )

        with self.assertRaises(ErrorConsumo):

            consumir_inventario_preparacion(
                primera.pk,
                cocinero
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        print('\nD6-60: OK. Consumo conservado y unidad protegida.')

    # =================================================
    # D6-61: RECHAZO Y SOLICITUDES DUPLICADAS
    # =================================================

    def test_D6_61_solicitudes_parciales(self):

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial()
        )

        primera, segunda = preparaciones

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_cancelaciones()

        repetida, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            solicitud.pk
        )

        with self.assertRaises(ErrorCancelacion):

            self.solicitar_parcial_prueba(
                pedido,
                [primera]
            )

        with self.assertRaises(ErrorCancelacion):

            solicitar_cancelacion_total(
                pedido.pk,
                pedido.cajero,
                solicitud.motivo
            )

        with self.assertRaises(ErrorCancelacion):

            self.aprobar_solicitud_cancelacion(
                solicitud
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        estado_pos_antes = self.obtener_estado_pos()

        solicitud, modificada = resolver_cancelacion_parcial(
            solicitud.pk,
            self.administrador,
            False,
            'No procede la solicitud.'
        )

        self.assertTrue(modificada)

        self.assertEqual(
            solicitud.estado,
            SolicitudCancelacionPedido.Estado.RECHAZADA
        )

        self.assertEqual(
            self.obtener_estado_pos(),
            estado_pos_antes
        )

        nueva, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        self.assertNotEqual(
            nueva.pk,
            solicitud.pk
        )

        self.verificar_inventario(
            fisica=100,
            reservada=60,
            disponible=40
        )

        print('\nD6-61: OK. Rechazo e idempotencia de solicitudes.')

    # =================================================
    # D6-62: PERMISOS Y UNIDADES INVALIDAS
    # =================================================

    def test_D6_62_validar_cancelacion_parcial(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial()
        )

        primera, segunda = preparaciones

        estado_antes = self.obtener_estado_cancelaciones()

        selecciones_invalidas = [
            [],
            [primera.pk, primera.pk],
            [primera.pk, segunda.pk],
            [0],
            [True],
            [999999]
        ]

        for seleccion in selecciones_invalidas:

            with self.assertRaises(ErrorCancelacion):

                solicitar_cancelacion_parcial(
                    pedido.pk,
                    pedido.cajero,
                    'Solicitud de prueba.',
                    seleccion
                )

        for usuario in (
            self.administrador,
            cocinero,
            None
        ):

            with self.assertRaises(ErrorCancelacion):

                solicitar_cancelacion_parcial(
                    pedido.pk,
                    usuario,
                    'Solicitud sin permiso.',
                    [segunda.pk]
                )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_cancelaciones()

        for usuario in (
            pedido.cajero,
            cocinero,
            None
        ):

            with self.assertRaises(ErrorCancelacion):

                resolver_cancelacion_parcial(
                    solicitud.pk,
                    usuario,
                    True,
                    'Autorización inválida.'
                )

        with self.assertRaises(ErrorCancelacion):

            self.aprobar_parcial_prueba(
                solicitud,
                destinos={
                    str(segunda.pk): 'Destino no aplicable.'
                }
            )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=60,
            disponible=40
        )

        print('\nD6-62: OK. Permisos y unidades invalidas protegidos.')

    # =================================================
    # D6-63: CONTINUAR LAS UNIDADES RESTANTES
    # =================================================

    def test_D6_63_cocina_despues_cancelacion_parcial(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=3
            )
        )

        primera, segunda, tercera = preparaciones

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [tercera]
        )

        self.assertTrue(creada)

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud
        )

        self.assertTrue(modificada)

        self.verificar_inventario(
            fisica=100,
            reservada=60,
            disponible=40
        )

        respuesta = self.ejecutar_accion_cocina(
            tercera.pk,
            'iniciar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            409
        )

        with self.assertRaises(ErrorConsumo):

            consumir_inventario_preparacion(
                tercera.pk,
                cocinero
            )

        for preparacion in (primera, segunda):

            self.verificar_accion_cocina_ok(
                preparacion,
                'iniciar',
                cocinero
            )

            self.verificar_accion_cocina_ok(
                preparacion,
                'finalizar',
                cocinero
            )

        pedido.refresh_from_db()
        reserva.refresh_from_db()
        tercera.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertTrue(tercera.cancelada)

        self.assertFalse(
            MovimientoInventario.objects.filter(
                preparacion=tercera
            ).exists()
        )

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.cantidad_consumida,
            Decimal('60.000')
        )

        self.assertEqual(
            asignacion.cantidad_liberada,
            Decimal('30.000')
        )

        self.assertEqual(
            asignacion.cantidad_pendiente,
            self.CERO
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-63: OK. Unidades restantes completadas normalmente.')

    # =================================================
    # D6-64: CANCELACION TOTAL DESPUES DE UNA PARCIAL
    # =================================================

    def test_D6_64_total_despues_de_parcial(self):

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=3
            )
        )

        primera, segunda, tercera = preparaciones

        parcial, creada = self.solicitar_parcial_prueba(
            pedido,
            [tercera]
        )

        self.assertTrue(creada)

        parcial, modificada = self.aprobar_parcial_prueba(
            parcial
        )

        self.assertTrue(modificada)

        total, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'El cliente decide cancelar todo lo restante.'
        )

        self.assertTrue(creada)

        with self.assertRaises(ErrorCancelacion):

            self.aprobar_parcial_prueba(
                total
            )

        total, modificada = self.aprobar_solicitud_cancelacion(
            total
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            total
        )

        self.assertEqual(
            reserva.detalles.get().cantidad_liberada,
            Decimal('90.000')
        )

        self.assertEqual(
            SolicitudCancelacionPedido.objects.filter(
                pedido=pedido,
                estado=SolicitudCancelacionPedido.Estado.APROBADA
            ).count(),
            2
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-64: OK. Cancelacion total posterior sin liberar dos veces.')

    # =================================================
    # D6-65: LIBERACION FEFO INVERSA
    # =================================================

    # =================================================
    # D6-65: LIBERACION FEFO INVERSA
    # =================================================

    def test_D6_65_cancelacion_parcial_fefo(self):

        cocinero = self.crear_cocinero_prueba()

        lote_temprano = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='CANCELACION-FEFO-001',
            cantidad=20,
            dias_caducidad=10
        )

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial()
        )

        primera, segunda = preparaciones

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud
        )

        self.assertTrue(modificada)

        temprana = reserva.detalles.get(
            lote=lote_temprano
        )

        posterior = reserva.detalles.get(
            lote=self.lote
        )

        self.assertEqual(
            temprana.cantidad_pendiente,
            Decimal('20.000')
        )

        self.assertEqual(
            temprana.cantidad_liberada,
            self.CERO
        )

        self.assertEqual(
            posterior.cantidad,
            Decimal('40.000')
        )

        self.assertEqual(
            posterior.cantidad_pendiente,
            Decimal('10.000')
        )

        self.assertEqual(
            posterior.cantidad_liberada,
            Decimal('30.000')
        )

        # =============================================
        # VERIFICAR EXISTENCIAS INDIVIDUALES
        # =============================================

        lote_temprano.refresh_from_db()

        self.lote.refresh_from_db()

        self.assertEqual(
            lote_temprano.existencia,
            Decimal('20.000')
        )

        self.assertEqual(
            self.lote.existencia,
            Decimal('100.000')
        )

        # =============================================
        # VERIFICAR INVENTARIO GENERAL DEL INGREDIENTE
        # =============================================

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        self.assertEqual(
            datos['existencia_fisica'],
            Decimal('120.000')
        )

        self.assertEqual(
            datos['existencia_reservada'],
            Decimal('30.000')
        )

        self.assertEqual(
            datos['existencia_disponible'],
            Decimal('90.000')
        )

        # =============================================
        # INICIAR LA PREPARACION RESTANTE
        # =============================================

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        movimientos = {
            movimiento.lote_id: movimiento.cantidad
            for movimiento in MovimientoInventario.objects.filter(
                preparacion=primera
            )
        }

        self.assertEqual(
            movimientos,
            {
                lote_temprano.pk: Decimal('-20.000'),
                self.lote.pk: Decimal('-10.000')
            }
        )

        # =============================================
        # VERIFICAR EXISTENCIAS FINALES POR LOTE
        # =============================================

        lote_temprano.refresh_from_db()

        self.lote.refresh_from_db()

        self.assertEqual(
            lote_temprano.existencia,
            self.CERO
        )

        self.assertEqual(
            self.lote.existencia,
            Decimal('90.000')
        )

        # =============================================
        # VERIFICAR INVENTARIO GENERAL FINAL
        # =============================================

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        self.assertEqual(
            datos['existencia_fisica'],
            Decimal('90.000')
        )

        self.assertEqual(
            datos['existencia_reservada'],
            self.CERO
        )

        self.assertEqual(
            datos['existencia_disponible'],
            Decimal('90.000')
        )

        # =============================================
        # VERIFICAR CIERRE DE RESERVA
        # =============================================

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        temprana.refresh_from_db()

        posterior.refresh_from_db()

        self.assertEqual(
            temprana.cantidad_consumida,
            Decimal('20.000')
        )

        self.assertEqual(
            temprana.cantidad_liberada,
            self.CERO
        )

        self.assertEqual(
            posterior.cantidad_consumida,
            Decimal('10.000')
        )

        self.assertEqual(
            posterior.cantidad_liberada,
            Decimal('30.000')
        )

        self.assertEqual(
            temprana.cantidad_pendiente,
            self.CERO
        )

        self.assertEqual(
            posterior.cantidad_pendiente,
            self.CERO
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=segunda
            ).count(),
            0
        )

        print('\nD6-65: OK. Liberacion parcial respetando FEFO.')

        print(
            'Lote temprano:',
            lote_temprano.existencia
        )

        print(
            'Lote posterior:',
            self.lote.existencia
        )

        print(
            'Existencia fisica total:',
            datos['existencia_fisica']
        )

        print(
            'Existencia reservada:',
            datos['existencia_reservada']
        )

        print(
            'Existencia disponible:',
            datos['existencia_disponible']
        )

    # =================================================
    # D6-66: ROLLBACK DE CANCELACION PARCIAL
    # =================================================

    def test_D6_66_cancelacion_parcial_rollback(self):

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial()
        )

        primera, segunda = preparaciones

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_cancelaciones()

        guardar_original = SolicitudCancelacionPedido.save

        def guardar_y_fallar(instancia, *args, **kwargs):

            guardar_original(
                instancia,
                *args,
                **kwargs
            )

            if (
                instancia.pk == solicitud.pk
                and instancia.estado
                == SolicitudCancelacionPedido.Estado.APROBADA
            ):

                self.assertTrue(
                    Preparacion.objects.get(
                        pk=segunda.pk
                    ).cancelada
                )

                self.assertEqual(
                    reserva.detalles.get().cantidad_liberada,
                    Decimal('30.000')
                )

                raise RuntimeError(
                    'Fallo simulado de cancelacion parcial'
                )

        with patch.object(
            SolicitudCancelacionPedido,
            'save',
            new=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado de cancelacion parcial'
            ):

                self.aprobar_parcial_prueba(
                    solicitud
                )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=60,
            disponible=40
        )

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud
        )

        self.assertTrue(modificada)

        self.verificar_inventario(
            fisica=100,
            reservada=30,
            disponible=70
        )

        print('\nD6-66: OK. Rollback de cancelacion parcial.')

    # =================================================
    # D6-67: CANCELACION PARCIAL VS COCINA
    # =================================================

    def test_D6_67_cancelacion_parcial_concurrente(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial()
        )

        primera, segunda = preparaciones

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        def cancelar():

            try:

                resolucion, modificada = self.aprobar_parcial_prueba(
                    solicitud
                )

                return (
                    'aprobada',
                    modificada
                )

            except ErrorCancelacion as error:

                return (
                    'conflicto',
                    str(error)
                )

        def iniciar():

            respuesta = self.ejecutar_accion_cocina(
                segunda.pk,
                'iniciar',
                cocinero
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_cancelacion, resultado_cocina = (
            self.ejecutar_simultaneamente(
                cancelar,
                iniciar
            )
        )

        if resultado_cancelacion[0] == 'aprobada':

            self.assertTrue(resultado_cancelacion[1])

            self.assertEqual(
                resultado_cocina[0],
                409
            )

            self.verificar_inventario(
                fisica=100,
                reservada=30,
                disponible=70
            )

        else:

            self.assertEqual(
                resultado_cocina[0],
                200,
                resultado_cocina[1]
            )

            self.assertIn(
                'destino',
                resultado_cancelacion[1].casefold()
            )

            solicitud, modificada = self.aprobar_parcial_prueba(
                solicitud,
                destinos={
                    str(segunda.pk): 'Unidad iniciada; se desecha.'
                }
            )

            self.assertTrue(modificada)

            self.verificar_inventario(
                fisica=70,
                reservada=30,
                disponible=40
            )

        primera.refresh_from_db()
        segunda.refresh_from_db()

        self.assertFalse(primera.cancelada)

        self.assertTrue(segunda.cancelada)

        self.assertEqual(
            reserva.detalles.get().cantidad_pendiente,
            Decimal('30.000')
        )

        print('\nD6-67: OK. Concurrencia entre cancelacion parcial y cocina.')

    # =================================================
    # D6-68: CANCELAR CON RESERVA CERRADA
    # =================================================

    def test_D6_68_cancelacion_parcial_reserva_cerrada(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial()
        )

        primera, segunda = preparaciones

        for preparacion in preparaciones:

            for accion in ('iniciar', 'finalizar'):

                self.verificar_accion_cocina_ok(
                    preparacion,
                    accion,
                    cocinero
                )

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        reserva_antes = ReservaInventario.objects.filter(
            pk=reserva.pk
        ).values().get()

        movimientos_antes = list(
            MovimientoInventario.objects.order_by('pk').values()
        )

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud,
            destinos={
                str(segunda.pk): 'Bebida terminada no entregada; se desecha.'
            }
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()
        primera.refresh_from_db()
        segunda.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertFalse(primera.cancelada)

        self.assertTrue(segunda.cancelada)

        self.assertEqual(
            segunda.estado,
            Preparacion.Estado.LISTO
        )

        self.assertEqual(
            ReservaInventario.objects.filter(
                pk=reserva.pk
            ).values().get(),
            reserva_antes
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by('pk').values()
            ),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-68: OK. Cancelacion parcial con reserva cerrada conservada.')

    # =================================================
    # D.6.4.2.2: ENTREGAS Y SERIALIZADORES
    # =================================================

    def ejecutar_entrega_prueba(self, pedido, usuario=None):

        cliente = APIClient()

        cliente.force_authenticate(
            user=usuario or pedido.cajero
        )

        return cliente.post(
            '/api/entregas/',
            {
                'pedido': pedido.pk,
                'observaciones': 'Entrega automatizada de prueba.'
            },
            format='json'
        )

    def completar_preparaciones_prueba(self, preparaciones):

        cocinero = self.crear_cocinero_prueba()

        for preparacion in preparaciones:

            for accion in ('iniciar', 'finalizar'):

                self.verificar_accion_cocina_ok(
                    preparacion,
                    accion,
                    cocinero
                )

        return cocinero

    def preparar_entrega_parcial(self):

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=3
            )
        )

        primera, segunda, tercera = preparaciones

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [tercera]
        )

        self.assertTrue(creada)

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()

        tercera.refresh_from_db()

        self.assertTrue(tercera.cancelada)

        return pedido, reserva, primera, segunda, tercera

    def obtener_estado_inventario_entrega(self):

        modelos = [
            LoteInventario,
            MovimientoInventario,
            ReservaInventario,
            DetalleReservaInventario,
            VentaCaja,
            TurnoCaja,
            DetallePedido,
            Preparacion,
            SolicitudCancelacionPedido
        ]

        return {
            modelo.__name__: list(
                modelo.objects.order_by('pk').values()
            )
            for modelo in modelos
        }

    # =================================================
    # D6-69: SERIALIZADORES
    # =================================================

    def test_D6_69_serializar_cancelacion_parcial(self):

        pedido, reserva, primera, segunda, tercera = (
            self.preparar_entrega_parcial()
        )

        datos_pedido = PedidoSerializer(
            pedido
        ).data

        detalle = datos_pedido['detalles'][0]

        self.assertEqual(
            detalle['cantidad'],
            3
        )

        self.assertEqual(
            detalle['cantidad_cancelada'],
            1
        )

        self.assertEqual(
            detalle['cantidad_activa'],
            2
        )

        self.assertEqual(
            Decimal(str(detalle['subtotal'])),
            Decimal('150.00')
        )

        datos_cocina = PedidoCocinaSerializer(
            pedido
        ).data

        detalle_cocina = datos_cocina['detalles'][0]

        self.assertEqual(
            detalle_cocina['cantidad_cancelada'],
            1
        )

        self.assertEqual(
            detalle_cocina['cantidad_activa'],
            2
        )

        unidades = {
            preparacion['id']: preparacion
            for preparacion in detalle_cocina['preparaciones']
        }

        self.assertFalse(
            unidades[primera.pk]['cancelada']
        )

        self.assertFalse(
            unidades[segunda.pk]['cancelada']
        )

        self.assertTrue(
            unidades[tercera.pk]['cancelada']
        )

        for campo in (
            'total',
            'metodo_pago',
            'efectivo_recibido',
            'cambio'
        ):

            self.assertNotIn(
                campo,
                datos_cocina
            )

        datos_entrega = PedidoEntregaSerializer(
            pedido
        ).data

        self.assertEqual(
            Decimal(str(datos_entrega['total'])),
            Decimal('150.00')
        )

        self.assertEqual(
            datos_entrega['detalles'][0]['cantidad'],
            3
        )

        detalle_entrega = datos_entrega['detalles_entrega'][0]

        self.assertEqual(
            detalle_entrega['cantidad_original'],
            3
        )

        self.assertEqual(
            detalle_entrega['cantidad'],
            2
        )

        self.assertEqual(
            detalle_entrega['cantidad_cancelada'],
            1
        )

        self.assertEqual(
            Decimal(str(detalle_entrega['subtotal_original'])),
            Decimal('150.00')
        )

        self.assertEqual(
            Decimal(str(detalle_entrega['subtotal'])),
            Decimal('100.00')
        )

        self.assertEqual(
            Decimal(str(datos_entrega['importe_articulos_activos'])),
            Decimal('100.00')
        )

        print('\nD6-69: OK. Cantidades historicas y operativas diferenciadas.')

    # =================================================
    # D6-70: ENTREGA PARCIALMENTE CANCELADA
    # =================================================

    def test_D6_70_entrega_cancelacion_parcial(self):

        pedido, reserva, primera, segunda, tercera = (
            self.preparar_entrega_parcial()
        )

        self.completar_preparaciones_prueba(
            [primera, segunda]
        )

        pedido.refresh_from_db()
        reserva.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        estado_antes = (
            self.obtener_estado_inventario_entrega()
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()
        tercera.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            Entrega.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.assertTrue(tercera.cancelada)

        self.assertEqual(
            tercera.estado,
            Preparacion.Estado.PENDIENTE
        )

        self.assertFalse(
            MovimientoInventario.objects.filter(
                preparacion=tercera
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_inventario_entrega(),
            estado_antes
        )

        self.assertEqual(
            pedido.total,
            Decimal('150.00')
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-70: OK. Entrega de unidades activas sin modificar inventario.')

    # =================================================
    # D6-71: UNIDADES ACTIVAS PENDIENTES
    # =================================================

    def test_D6_71_entrega_con_unidades_pendientes(self):

        pedido, reserva, primera, segunda, tercera = (
            self.preparar_entrega_parcial()
        )

        self.completar_preparaciones_prueba(
            [primera]
        )

        estado_antes = self.obtener_estado_cancelaciones()

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertIn(
            respuesta.status_code,
            (400, 409),
            respuesta.content.decode()
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.assertFalse(
            Entrega.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.verificar_inventario(
            fisica=70,
            reservada=30,
            disponible=40
        )

        print('\nD6-71: OK. Entrega anticipada rechazada.')

    # =================================================
    # D6-72: PEDIDO TOTALMENTE CANCELADO
    # =================================================

    def test_D6_72_entrega_pedido_cancelado(self):

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion()
        )

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud
            )
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()

        datos = PedidoEntregaSerializer(
            pedido
        ).data

        self.assertEqual(
            datos['detalles_entrega'],
            []
        )

        self.assertEqual(
            datos['detalles'][0]['cantidad_cancelada'],
            1
        )

        self.assertEqual(
            datos['detalles'][0]['cantidad_activa'],
            0
        )

        self.assertEqual(
            Decimal(str(datos['importe_articulos_activos'])),
            Decimal('0.00')
        )

        estado_antes = self.obtener_estado_cancelaciones()

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertIn(
            respuesta.status_code,
            (400, 409),
            respuesta.content.decode()
        )

        self.assertFalse(
            Entrega.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-72: OK. Pedido totalmente cancelado protegido.')

    # =================================================
    # D6-73: ENTREGA HISTORICA SIN RESERVA
    # =================================================

    def test_D6_73_entrega_historica(self):

        cliente_pos, turno = self.preparar_pos()

        pedido = self.crear_pedido()

        Pedido.objects.filter(
            pk=pedido.pk
        ).update(
            cajero_id=turno.colaborador_id,
            pago_confirmado=True,
            requiere_reserva_inventario=False
        )

        pedido.refresh_from_db()

        preparacion = Preparacion.objects.create(
            detalle=pedido.detalles.get(),
            numero_unidad=1
        )

        self.completar_preparaciones_prueba(
            [preparacion]
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        estado_antes = (
            self.obtener_estado_inventario_entrega()
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertFalse(
            ReservaInventario.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.assertFalse(
            MovimientoInventario.objects.filter(
                preparacion=preparacion
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_inventario_entrega(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-73: OK. Entrega historica sin consumo retroactivo.')

    # =================================================
    # D6-74: ENTREGA DUPLICADA
    # =================================================

    def test_D6_74_entrega_duplicada(self):

        pedido, reserva, primera, segunda, tercera = (
            self.preparar_entrega_parcial()
        )

        self.completar_preparaciones_prueba(
            [primera, segunda]
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        estado_antes = self.obtener_estado_cancelaciones()

        entrega_original = Entrega.objects.get(
            pedido=pedido
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertIn(
            respuesta.status_code,
            (400, 409),
            respuesta.content.decode()
        )

        self.assertEqual(
            Entrega.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            Entrega.objects.get(
                pedido=pedido
            ).pk,
            entrega_original.pk
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-74: OK. Entrega duplicada rechazada.')

    # =================================================
    # D6-75: RESERVAS INCONSISTENTES
    # =================================================

    def test_D6_75_entrega_reserva_inconsistente(self):

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        self.completar_preparaciones_prueba(
            preparaciones
        )

        pedido.refresh_from_db()
        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        # Simular una reserva no cerrada.
        # Solamente en la base temporal de pruebas.

        ReservaInventario.objects.filter(
            pk=reserva.pk
        ).update(
            estado=ReservaInventario.Estado.CONFIRMADA,
            fecha_cierre=None,
            motivo_cierre=''
        )

        estado_antes = self.obtener_estado_cancelaciones()

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertIn(
            respuesta.status_code,
            (400, 409),
            respuesta.content.decode()
        )

        self.assertIn(
            'reserva',
            str(respuesta.json()).casefold()
        )

        self.assertFalse(
            Entrega.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        # Restaurar el estado legítimo de la reserva.

        ReservaInventario.objects.filter(
            pk=reserva.pk
        ).update(
            estado=ReservaInventario.Estado.CERRADA,
            fecha_cierre=reserva.fecha_cierre,
            motivo_cierre=reserva.motivo_cierre
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-75: OK. Entrega bloqueada ante reserva inconsistente.')

    # =================================================
    # D6-76: CANCELACION PARCIAL VS ENTREGA
    # =================================================

    def test_D6_76_cancelacion_parcial_vs_entrega(self):

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial()
        )

        primera, segunda = preparaciones

        self.completar_preparaciones_prueba(
            preparaciones
        )

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        inventario_antes = list(
            MovimientoInventario.objects.order_by(
                'pk'
            ).values()
        )

        def cancelar():

            try:

                resolucion, modificada = self.aprobar_parcial_prueba(
                    solicitud,
                    destinos={
                        str(segunda.pk): (
                            'Producto terminado; se desecha.'
                        )
                    }
                )

                return (
                    'aprobada',
                    modificada
                )

            except ErrorCancelacion as error:

                return (
                    'conflicto',
                    str(error)
                )

        def entregar():

            respuesta = self.ejecutar_entrega_prueba(
                pedido
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_cancelacion, resultado_entrega = (
            self.ejecutar_simultaneamente(
                cancelar,
                entregar
            )
        )

        self.assertEqual(
            resultado_entrega[0],
            201,
            resultado_entrega[1]
        )

        pedido.refresh_from_db()
        solicitud.refresh_from_db()
        primera.refresh_from_db()
        segunda.refresh_from_db()
        reserva.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            Entrega.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.assertFalse(
            primera.cancelada
        )

        if resultado_cancelacion[0] == 'aprobada':

            self.assertTrue(
                resultado_cancelacion[1]
            )

            self.assertTrue(
                segunda.cancelada
            )

            self.assertEqual(
                solicitud.estado,
                SolicitudCancelacionPedido.Estado.APROBADA
            )

        else:

            self.assertFalse(
                segunda.cancelada
            )

            self.assertEqual(
                solicitud.estado,
                SolicitudCancelacionPedido.Estado.PENDIENTE
            )

            self.assertIn(
                'estado',
                resultado_cancelacion[1].casefold()
            )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by(
                    'pk'
                ).values()
            ),
            inventario_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-76: OK. Cancelacion y entrega concurrentes protegidas.')

        print(
            'Cancelacion:',
            resultado_cancelacion[0],
            '| Entrega:',
            resultado_entrega[0]
        )


    # =================================================
    # D.6.4.3.1: MODELOS DE REASIGNACION
    # =================================================

    def preparar_auditoria_reasignacion(self):

        lote_temprano = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-FEFO-001',
            cantidad=20,
            dias_caducidad=10
        )

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        origen = reserva.detalles.get(
            lote=lote_temprano
        )

        destino = reserva.detalles.get(
            lote=self.lote
        )

        self.assertEqual(
            origen.cantidad,
            Decimal('20.000')
        )

        self.assertEqual(
            posterior := destino.cantidad,
            Decimal('60.000')
        )

        return pedido, reserva, origen, destino

    def crear_cabecera_reasignacion_prueba(
        self,
        reserva,
        clave=None
    ):

        return ReasignacionReservaInventario.objects.create(
            reserva=reserva,
            administrador=self.administrador,
            clave_operacion=clave or uuid4(),
            motivo='Registro de auditoría de prueba.'
        )

    # =================================================
    # D6-77: ESTRUCTURA DE AUDITORIA
    # =================================================

    def test_D6_77_modelo_reasignacion(self):

        pedido, reserva, origen, destino = (
            self.preparar_auditoria_reasignacion()
        )

        estado_antes = self.obtener_estado_cancelaciones()

        operacion = self.crear_cabecera_reasignacion_prueba(
            reserva
        )

        detalle = DetalleReasignacionReserva.objects.create(
            reasignacion=operacion,
            origen=origen,
            destino=destino,
            cantidad=Decimal('10.000')
        )

        operacion.refresh_from_db()
        detalle.refresh_from_db()

        self.assertEqual(
            operacion.reserva_id,
            reserva.pk
        )

        self.assertEqual(
            operacion.administrador_id,
            self.administrador.pk
        )

        self.assertIsNotNone(
            operacion.clave_operacion
        )

        self.assertIsNotNone(
            operacion.fecha
        )

        self.assertEqual(
            detalle.origen_id,
            origen.pk
        )

        self.assertEqual(
            detalle.destino_id,
            destino.pk
        )

        self.assertEqual(
            detalle.cantidad,
            Decimal('10.000')
        )

        self.assertEqual(
            operacion.detalles.count(),
            1
        )

        self.assertEqual(
            reserva.reasignaciones.count(),
            1
        )

        self.assertEqual(
            origen.traslados_salida.count(),
            1
        )

        self.assertEqual(
            destino.traslados_entrada.count(),
            1
        )

        # En esta prueba solo se registra una estructura
        # de auditoria simulada. No se ejecuta un traslado.

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        self.assertEqual(
            datos['existencia_fisica'],
            Decimal('120.000')
        )

        self.assertEqual(
            datos['existencia_reservada'],
            Decimal('80.000')
        )

        self.assertEqual(
            datos['existencia_disponible'],
            Decimal('40.000')
        )

        print('\nD6-77: OK. Estructura de auditoria registrada.')

    # =================================================
    # D6-78: IDENTIFICADORES Y TRASLADOS DUPLICADOS
    # =================================================

    def test_D6_78_reasignacion_duplicados(self):

        pedido, reserva, origen, destino = (
            self.preparar_auditoria_reasignacion()
        )

        clave = uuid4()

        operacion = self.crear_cabecera_reasignacion_prueba(
            reserva,
            clave=clave
        )

        estado_antes = self.obtener_estado_cancelaciones()

        # El UUID no puede repetirse.

        with self.assertRaises(IntegrityError):

            with transaction.atomic():

                self.crear_cabecera_reasignacion_prueba(
                    reserva,
                    clave=clave
                )

        self.assertEqual(
            ReasignacionReservaInventario.objects.filter(
                clave_operacion=clave
            ).count(),
            1
        )

        DetalleReasignacionReserva.objects.create(
            reasignacion=operacion,
            origen=origen,
            destino=destino,
            cantidad=Decimal('10.000')
        )

        # Una misma operacion no puede tener dos
        # registros para el mismo origen y destino.

        with self.assertRaises(IntegrityError):

            with transaction.atomic():

                DetalleReasignacionReserva.objects.create(
                    reasignacion=operacion,
                    origen=origen,
                    destino=destino,
                    cantidad=Decimal('5.000')
                )

        self.assertEqual(
            operacion.detalles.count(),
            1
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        print('\nD6-78: OK. UUID y traslados duplicados protegidos.')

    # =================================================
    # D6-79: RESTRICCIONES DE CANTIDAD Y DESTINO
    # =================================================

    def test_D6_79_reasignacion_restricciones(self):

        pedido, reserva, origen, destino = (
            self.preparar_auditoria_reasignacion()
        )

        operacion = self.crear_cabecera_reasignacion_prueba(
            reserva
        )

        estado_antes = self.obtener_estado_cancelaciones()

        # Rechazar cantidades cero y negativas.

        for cantidad in (
            Decimal('0.000'),
            Decimal('-1.000')
        ):

            with self.assertRaises(IntegrityError):

                with transaction.atomic():

                    DetalleReasignacionReserva.objects.create(
                        reasignacion=operacion,
                        origen=origen,
                        destino=destino,
                        cantidad=cantidad
                    )

        # Rechazar traslado hacia la misma asignacion.

        with self.assertRaises(IntegrityError):

            with transaction.atomic():

                DetalleReasignacionReserva.objects.create(
                    reasignacion=operacion,
                    origen=origen,
                    destino=origen,
                    cantidad=Decimal('10.000')
                )

        self.assertEqual(
            operacion.detalles.count(),
            0
        )

        # Confirmar que un registro valido si se permite.

        detalle = DetalleReasignacionReserva.objects.create(
            reasignacion=operacion,
            origen=origen,
            destino=destino,
            cantidad=Decimal('10.000')
        )

        self.assertIsNotNone(
            detalle.pk
        )

        self.assertEqual(
            operacion.detalles.count(),
            1
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        print('\nD6-79: OK. Restricciones de cantidad y destino correctas.')

    # =================================================
    # D6-80: PROTECCION DE TRAZABILIDAD
    # =================================================

    def test_D6_80_reasignacion_proteger_historial(self):

        pedido, reserva, origen, destino = (
            self.preparar_auditoria_reasignacion()
        )

        operacion = self.crear_cabecera_reasignacion_prueba(
            reserva
        )

        detalle = DetalleReasignacionReserva.objects.create(
            reasignacion=operacion,
            origen=origen,
            destino=destino,
            cantidad=Decimal('10.000')
        )

        estado_antes = self.obtener_estado_cancelaciones()

        # No permitir eliminar la asignacion de origen.

        with self.assertRaises(ProtectedError) as error:

            origen.delete()

        self.assertIn(
            detalle,
            error.exception.protected_objects
        )

        # No permitir eliminar la asignacion de destino.

        with self.assertRaises(ProtectedError) as error:

            destino.delete()

        self.assertIn(
            detalle,
            error.exception.protected_objects
        )

        # No permitir eliminar la cabecera que tiene
        # registros de traslado asociados.

        with self.assertRaises(ProtectedError) as error:

            operacion.delete()

        self.assertIn(
            detalle,
            error.exception.protected_objects
        )

        self.assertTrue(
            ReasignacionReservaInventario.objects.filter(
                pk=operacion.pk
            ).exists()
        )

        self.assertTrue(
            DetalleReasignacionReserva.objects.filter(
                pk=detalle.pk
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        print('\nD6-80: OK. Historial de reasignaciones protegido.')

    # =================================================
    # D.6.4.3.2: CONTABILIDAD DE REASIGNACIONES
    # =================================================

    def preparar_traslado_contable(
        self,
        cantidad=1,
        cocinero=None
    ):

        if cantidad == 1:

            pedido, reserva, preparaciones = (
                self.preparar_pedido_cocina()
            )

        else:

            pedido, reserva, preparaciones = (
                self.preparar_cancelacion_parcial(
                    cantidad=cantidad
                )
            )

        if cocinero is not None:

            self.verificar_accion_cocina_ok(
                preparaciones[0],
                'iniciar',
                cocinero
            )

        origen = reserva.detalles.get(
            lote=self.lote
        )

        lote_destino = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-CONTABLE-001',
            cantidad=100,
            dias_caducidad=60
        )

        # Simular la caducidad exclusivamente
        # dentro de la base temporal.

        LoteInventario.objects.filter(
            pk=self.lote.pk
        ).update(
            fecha_caducidad=timezone.localdate()
        )

        origen.refresh_from_db()

        cantidad_traslado = origen.cantidad_pendiente

        self.assertGreater(
            cantidad_traslado,
            self.CERO
        )

        movimientos_antes = list(
            MovimientoInventario.objects.order_by(
                'pk'
            ).values()
        )

        lotes_antes = list(
            LoteInventario.objects.order_by(
                'pk'
            ).values()
        )

        # =============================================
        # SIMULACION CONTABLE PARA PRUEBAS
        # NO ES EL SERVICIO REAL DE REASIGNACION
        # =============================================

        with transaction.atomic():

            origen.cantidad_reasignada += (
                cantidad_traslado
            )

            origen.save(
                update_fields=[
                    'cantidad_reasignada',
                    'update'
                ]
            )

            destino = DetalleReservaInventario.objects.create(
                reserva=reserva,
                detalle_pedido_id=origen.detalle_pedido_id,
                lote=lote_destino,
                unidad=origen.unidad,
                cantidad=cantidad_traslado
            )

            operacion = (
                self.crear_cabecera_reasignacion_prueba(
                    reserva
                )
            )

            DetalleReasignacionReserva.objects.create(
                reasignacion=operacion,
                origen=origen,
                destino=destino,
                cantidad=cantidad_traslado
            )

        origen.refresh_from_db()
        destino.refresh_from_db()
        reserva.refresh_from_db()
        pedido.refresh_from_db()

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by(
                    'pk'
                ).values()
            ),
            movimientos_antes
        )

        self.assertEqual(
            list(
                LoteInventario.objects.order_by(
                    'pk'
                ).values()
            ),
            lotes_antes
        )

        return (
            pedido,
            reserva,
            preparaciones,
            origen,
            destino
        )

    # =================================================
    # D6-81: RESTRICCIONES DEL NUEVO CONTADOR
    # =================================================

    def test_D6_81_restricciones_reasignacion(self):

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.cantidad_reasignada,
            self.CERO
        )

        self.assertEqual(
            asignacion.cantidad_neta,
            Decimal('80.000')
        )

        self.assertEqual(
            asignacion.cantidad_pendiente,
            Decimal('80.000')
        )

        estado_antes = self.obtener_estado_cancelaciones()

        casos_invalidos = [
            {
                'cantidad_reasignada': Decimal('-1.000')
            },
            {
                'cantidad_reasignada': Decimal('81.000')
            },
            {
                'cantidad_consumida': Decimal('10.000'),
                'cantidad_liberada': Decimal('20.000'),
                'cantidad_reasignada': Decimal('51.000')
            }
        ]

        for datos in casos_invalidos:

            with self.assertRaises(IntegrityError):

                with transaction.atomic():

                    DetalleReservaInventario.objects.filter(
                        pk=asignacion.pk
                    ).update(**datos)

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        print('\nD6-81: OK. Restricciones de reasignacion protegidas.')

    # =================================================
    # D6-82: CONTABILIDAD Y DISPONIBILIDAD
    # =================================================

    def test_D6_82_contabilidad_reasignacion(self):

        pedido, reserva, preparaciones, origen, destino = (
            self.preparar_traslado_contable()
        )

        self.assertEqual(
            origen.cantidad,
            Decimal('80.000')
        )

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('80.000')
        )

        self.assertEqual(
            origen.cantidad_consumida,
            self.CERO
        )

        self.assertEqual(
            origen.cantidad_liberada,
            self.CERO
        )

        self.assertEqual(
            origen.cantidad_neta,
            self.CERO
        )

        self.assertEqual(
            origen.cantidad_pendiente,
            self.CERO
        )

        self.assertEqual(
            destino.cantidad,
            Decimal('80.000')
        )

        self.assertEqual(
            destino.cantidad_neta,
            Decimal('80.000')
        )

        self.assertEqual(
            destino.cantidad_pendiente,
            Decimal('80.000')
        )

        self.assertEqual(
            destino.cantidad_reasignada,
            self.CERO
        )

        self.assertEqual(
            sum(
                asignacion.cantidad_neta
                for asignacion in reserva.detalles.all()
            ),
            Decimal('80.000')
        )

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        esperados = {
            'existencia_fisica': '200.000',
            'existencia_vencida': '100.000',
            'existencia_vigente': '100.000',
            'existencia_reservada': '80.000',
            'existencia_reservada_vigente': '80.000',
            'existencia_reservada_vencida': '0.000',
            'existencia_disponible': '20.000'
        }

        for campo, esperado in esperados.items():

            self.assertEqual(
                datos[campo],
                Decimal(esperado),
                campo
            )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CONFIRMADA
        )

        print('\nD6-82: OK. Contabilidad y disponibilidad conservadas.')

    # =================================================
    # D6-83: PROTECCION DE EXISTENCIAS COMPROMETIDAS
    # =================================================

    def test_D6_83_proteccion_stock_reasignado(self):

        pedido, reserva, preparaciones, origen, destino = (
            self.preparar_traslado_contable()
        )

        estado_antes = self.obtener_estado_cancelaciones()

        with transaction.atomic():

            ingrediente = Ingrediente.objects.select_for_update().get(
                pk=self.ingrediente.pk
            )

            disponibles = obtener_lotes_bloqueados({
                ingrediente.pk: ingrediente
            })

            registros = disponibles[ingrediente.pk]

            self.assertEqual(
                len(registros),
                1
            )

            self.assertEqual(
                registros[0]['lote'].pk,
                destino.lote_id
            )

            self.assertEqual(
                registros[0]['disponible'],
                Decimal('20.000')
            )

            self.assertEqual(
                obtener_cantidad_comprometida_lote(
                    origen.lote_id
                ),
                self.CERO
            )

            self.assertEqual(
                obtener_cantidad_comprometida_lote(
                    destino.lote_id
                ),
                Decimal('80.000')
            )

            # El lote vencido ya no tiene
            # cantidades comprometidas.

            validar_existencia_no_comprometida(
                origen.lote,
                self.CERO
            )

            # El lote destino debe conservar
            # los 80 gramos reservados.

            validar_existencia_no_comprometida(
                destino.lote,
                Decimal('80.000')
            )

            with self.assertRaises(ErrorInventario):

                validar_existencia_no_comprometida(
                    destino.lote,
                    Decimal('79.999')
                )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        print('\nD6-83: OK. Existencias comprometidas protegidas.')

    # =================================================
    # D6-84: SERIALIZADORES Y ALERTAS
    # =================================================

    def test_D6_84_alertas_reasignacion(self):

        pedido, reserva, preparaciones, origen, destino = (
            self.preparar_traslado_contable()
        )

        datos_origen = DetalleReservaInventarioSerializer(
            origen
        ).data

        datos_destino = DetalleReservaInventarioSerializer(
            destino
        ).data

        self.assertEqual(
            Decimal(str(datos_origen['cantidad_reasignada'])),
            Decimal('80.000')
        )

        self.assertEqual(
            Decimal(str(datos_origen['cantidad_neta'])),
            self.CERO
        )

        self.assertEqual(
            Decimal(str(datos_origen['cantidad_pendiente'])),
            self.CERO
        )

        self.assertTrue(
            datos_origen['lote_vencido']
        )

        self.assertFalse(
            datos_origen['requiere_atencion']
        )

        self.assertFalse(
            datos_destino['lote_vencido']
        )

        self.assertFalse(
            datos_destino['requiere_atencion']
        )

        self.assertEqual(
            Decimal(str(datos_destino['cantidad_pendiente'])),
            Decimal('80.000')
        )

        cliente = APIClient()

        cliente.force_authenticate(
            user=self.administrador
        )

        respuesta = cliente.get(
            '/api/inventario/alertas/'
        )

        self.assertEqual(
            respuesta.status_code,
            200,
            respuesta.content.decode()
        )

        datos = respuesta.json()

        ids_vencidos = {
            registro['id']
            for registro in datos['lotes_vencidos']
        }

        self.assertIn(
            origen.lote_id,
            ids_vencidos
        )

        ids_asignaciones_vencidas = {
            registro['id']
            for registro in datos['mercancia_reservada_vencida']
        }

        self.assertNotIn(
            origen.pk,
            ids_asignaciones_vencidas
        )

        self.assertNotIn(
            destino.pk,
            ids_asignaciones_vencidas
        )

        print('\nD6-84: OK. Alertas y serializadores actualizados.')

    # =================================================
    # D6-85: CONSUMIR Y ENTREGAR DESPUES DEL TRASLADO
    # =================================================

    def test_D6_85_consumo_entrega_reasignacion(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones, origen, destino = (
            self.preparar_traslado_contable(
                cantidad=2,
                cocinero=cocinero
            )
        )

        primera, segunda = preparaciones

        self.assertEqual(
            origen.cantidad_consumida,
            Decimal('30.000')
        )

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('30.000')
        )

        self.assertEqual(
            origen.cantidad_pendiente,
            self.CERO
        )

        movimiento_original = (
            MovimientoInventario.objects.filter(
                preparacion=primera
            ).values().get()
        )

        self.assertEqual(
            movimiento_original['lote_id'],
            origen.lote_id
        )

        self.assertEqual(
            movimiento_original['cantidad'],
            Decimal('-30.000')
        )

        # La primera unidad fue iniciada antes
        # de la caducidad del lote original.

        self.verificar_accion_cocina_ok(
            primera,
            'finalizar',
            cocinero
        )

        # La segunda debe consumir del lote destino.

        self.verificar_accion_cocina_ok(
            segunda,
            'iniciar',
            cocinero
        )

        self.verificar_accion_cocina_ok(
            segunda,
            'finalizar',
            cocinero
        )

        movimiento_nuevo = (
            MovimientoInventario.objects.get(
                preparacion=segunda
            )
        )

        self.assertEqual(
            movimiento_nuevo.lote_id,
            destino.lote_id
        )

        self.assertEqual(
            movimiento_nuevo.cantidad,
            Decimal('-30.000')
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=primera
            ).values().get(),
            movimiento_original
        )

        reserva.refresh_from_db()
        pedido.refresh_from_db()
        origen.refresh_from_db()
        destino.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            origen.cantidad_consumida,
            Decimal('30.000')
        )

        self.assertEqual(
            destino.cantidad_consumida,
            Decimal('30.000')
        )

        self.assertEqual(
            origen.cantidad_pendiente,
            self.CERO
        )

        self.assertEqual(
            destino.cantidad_pendiente,
            self.CERO
        )

        estado_antes = (
            self.obtener_estado_inventario_entrega()
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            self.obtener_estado_inventario_entrega(),
            estado_antes
        )

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        self.assertEqual(
            datos['existencia_fisica'],
            Decimal('140.000')
        )

        self.assertEqual(
            datos['existencia_reservada'],
            self.CERO
        )

        self.assertEqual(
            datos['existencia_vencida'],
            Decimal('70.000')
        )

        self.assertEqual(
            datos['existencia_disponible'],
            Decimal('70.000')
        )

        print('\nD6-85: OK. Consumo historico, nuevo consumo y entrega correctos.')

    # =================================================
    # D6-86: CANCELACIONES DESPUES DEL TRASLADO
    # =================================================

    def test_D6_86_cancelaciones_reasignacion(self):

        pedido, reserva, preparaciones, origen, destino = (
            self.preparar_traslado_contable(
                cantidad=3
            )
        )

        primera, segunda, tercera = preparaciones

        movimientos_antes = list(
            MovimientoInventario.objects.order_by(
                'pk'
            ).values()
        )

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [tercera]
        )

        self.assertTrue(creada)

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud
        )

        self.assertTrue(modificada)

        origen.refresh_from_db()
        destino.refresh_from_db()

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('90.000')
        )

        self.assertEqual(
            origen.cantidad_liberada,
            self.CERO
        )

        self.assertEqual(
            destino.cantidad_liberada,
            Decimal('30.000')
        )

        self.assertEqual(
            destino.cantidad_pendiente,
            Decimal('60.000')
        )

        total, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'Cancelar todas las unidades restantes.'
        )

        self.assertTrue(creada)

        total, modificada = self.aprobar_solicitud_cancelacion(
            total
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            total
        )

        origen.refresh_from_db()
        destino.refresh_from_db()

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('90.000')
        )

        self.assertEqual(
            origen.cantidad_liberada,
            self.CERO
        )

        self.assertEqual(
            destino.cantidad_liberada,
            Decimal('90.000')
        )

        self.assertEqual(
            destino.cantidad_pendiente,
            self.CERO
        )

        resumen_origen = next(
            item
            for item in total.resumen_inventario
            if item['asignacion_id'] == origen.pk
        )

        self.assertEqual(
            resumen_origen['cantidad_reasignada'],
            '90.000'
        )

        self.assertEqual(
            resumen_origen['cantidad_liberada'],
            '0.000'
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by(
                    'pk'
                ).values()
            ),
            movimientos_antes
        )

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        self.assertEqual(
            datos['existencia_fisica'],
            Decimal('200.000')
        )

        self.assertEqual(
            datos['existencia_reservada'],
            self.CERO
        )

        self.assertEqual(
            datos['existencia_disponible'],
            Decimal('100.000')
        )

        estado_antes = self.obtener_estado_cancelaciones()

        repetida, modificada = self.aprobar_solicitud_cancelacion(
            total
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            total.pk
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        print('\nD6-86: OK. Cancelaciones sin duplicar cantidades reasignadas.')

    # =================================================
    # D6-87: COMPATIBILIDAD DE RESUMENES HISTORICOS
    # =================================================

    def test_D6_87_cancelacion_historica_reasignacion(self):

        pedido, reserva, preparaciones, solicitud = (
            self.preparar_solicitud_cancelacion()
        )

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud
            )
        )

        self.assertTrue(modificada)

        # Estructura que tenian los resumenes
        # antes de incorporar las reasignaciones.

        resumen_historico = [
            {
                clave: valor
                for clave, valor in item.items()
                if clave != 'cantidad_reasignada'
            }
            for item in solicitud.resumen_inventario
        ]

        SolicitudCancelacionPedido.objects.filter(
            pk=solicitud.pk
        ).update(
            resumen_inventario=resumen_historico
        )

        solicitud.refresh_from_db()

        estado_antes = self.obtener_estado_cancelaciones()

        repetida, modificada = self.aprobar_solicitud_cancelacion(
            solicitud
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            solicitud.pk
        )

        self.assertEqual(
            repetida.resumen_inventario,
            resumen_historico
        )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-87: OK. Resumenes historicos compatibles.')

    # =================================================
    # D6-88: PROTEGER RESERVAS SIN CONFIRMAR
    # =================================================

    def test_D6_88_reasignacion_reserva_pendiente(self):

        pedido = self.crear_pedido()

        reserva, creada = reservar_inventario_pedido(
            pedido.pk
        )

        self.assertTrue(creada)

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.PENDIENTE
        )

        asignacion = reserva.detalles.get()

        # Simular una inconsistencia.
        # No representa una reasignacion autorizada.

        asignacion.cantidad_reasignada = Decimal(
            '10.000'
        )

        asignacion.save(
            update_fields=[
                'cantidad_reasignada',
                'update'
            ]
        )

        estado_antes = self.obtener_estado_cancelaciones()

        with self.assertRaises(ErrorReserva):

            validar_reserva_sin_movimientos(
                [asignacion]
            )

        with self.assertRaises(ErrorReserva):

            reservar_inventario_pedido(
                pedido.pk
            )

        with self.assertRaises(ErrorReserva):

            with transaction.atomic():

                Pedido.objects.filter(
                    pk=pedido.pk
                ).update(
                    pago_confirmado=True
                )

                confirmar_reserva(
                    pedido.pk
                )

        self.assertEqual(
            self.obtener_estado_cancelaciones(),
            estado_antes
        )

        pedido.refresh_from_db()
        reserva.refresh_from_db()

        self.assertFalse(
            pedido.pago_confirmado
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.PENDIENTE
        )

        self.assertEqual(
            ReasignacionReservaInventario.objects.filter(
                reserva=reserva
            ).count(),
            0
        )

        print('\nD6-88: OK. Reservas sin confirmar protegidas.')

    # =================================================
    # D.6.4.3.3: SERVICIO DE REASIGNACIONES
    # =================================================

    def vencer_lote_prueba(self, lote):

        LoteInventario.objects.filter(
            pk=lote.pk
        ).update(
            fecha_caducidad=timezone.localdate()
        )

        lote.refresh_from_db()

    def preparar_reasignacion_real(self):

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        origen = reserva.detalles.get(
            lote=self.lote
        )

        lote_destino = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-REAL-001',
            cantidad=100,
            dias_caducidad=60
        )

        self.vencer_lote_prueba(
            self.lote
        )

        return (
            pedido,
            reserva,
            preparaciones,
            origen,
            lote_destino
        )

    def ejecutar_reasignacion_prueba(
        self,
        pedido,
        clave,
        motivo='Sustitución de mercancía reservada vencida.'
    ):

        return reasignar_lotes_vencidos(
            pedido_id=pedido.pk,
            administrador=self.administrador,
            clave_operacion=clave,
            motivo=motivo
        )

    def obtener_estado_reasignaciones(self):

        estado = self.obtener_estado_cancelaciones()

        for modelo in (
            ReasignacionReservaInventario,
            DetalleReasignacionReserva
        ):

            estado[modelo.__name__] = list(
                modelo.objects.order_by('pk').values()
            )

        return estado

    def obtener_estado_fisico_reasignacion(self):

        modelos = [
            LoteInventario,
            MovimientoInventario,
            Pedido,
            DetallePedido,
            Preparacion,
            ReservaInventario,
            VentaCaja,
            TurnoCaja,
            SolicitudCancelacionPedido
        ]

        return {
            modelo.__name__: list(
                modelo.objects.order_by('pk').values()
            )
            for modelo in modelos
        }

    def verificar_disponibilidad_reasignacion(
        self,
        fisica,
        reservada,
        disponible,
        reservada_vencida=0
    ):

        datos = consultar_disponibilidad_ingrediente(
            self.ingrediente.pk
        )

        esperados = {
            'existencia_fisica': fisica,
            'existencia_reservada': reservada,
            'existencia_disponible': disponible,
            'existencia_reservada_vencida': reservada_vencida
        }

        for campo, valor in esperados.items():

            self.assertEqual(
                datos[campo],
                Decimal(str(valor)),
                campo
            )


            # =================================================
    # D6-89: REASIGNACION COMPLETA
    # =================================================

    def test_D6_89_reasignacion_completa(self):

        pedido, reserva, preparaciones, origen, lote_destino = (
            self.preparar_reasignacion_real()
        )

        estado_fisico_antes = (
            self.obtener_estado_fisico_reasignacion()
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=200,
            reservada=80,
            disponible=100,
            reservada_vencida=80
        )

        clave = uuid4()

        operacion, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            clave
        )

        self.assertTrue(creada)

        self.assertEqual(
            operacion.clave_operacion,
            clave
        )

        self.assertEqual(
            operacion.administrador_id,
            self.administrador.pk
        )

        self.assertEqual(
            operacion.reserva_id,
            reserva.pk
        )

        origen.refresh_from_db()

        destino = reserva.detalles.get(
            lote=lote_destino
        )

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('80.000')
        )

        self.assertEqual(
            origen.cantidad_pendiente,
            self.CERO
        )

        self.assertEqual(
            origen.cantidad_liberada,
            self.CERO
        )

        self.assertEqual(
            destino.cantidad_pendiente,
            Decimal('80.000')
        )

        traslado = operacion.detalles.get()

        self.assertEqual(
            traslado.origen_id,
            origen.pk
        )

        self.assertEqual(
            traslado.destino_id,
            destino.pk
        )

        self.assertEqual(
            traslado.cantidad,
            Decimal('80.000')
        )

        self.assertEqual(
            self.obtener_estado_fisico_reasignacion(),
            estado_fisico_antes
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=200,
            reservada=80,
            disponible=20
        )

        print('\nD6-89: OK. Reasignacion completa sin modificar stock fisico.')

    # =================================================
    # D6-90: FEFO EN VARIOS LOTES
    # =================================================

    def test_D6_90_reasignacion_fefo(self):

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        origen = reserva.detalles.get()

        temprano = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-TEMPRANO',
            cantidad=20,
            dias_caducidad=10
        )

        posterior = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-POSTERIOR',
            cantidad=100,
            dias_caducidad=60
        )

        ultimo = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-ULTIMO',
            cantidad=100,
            dias_caducidad=90
        )

        self.vencer_lote_prueba(
            self.lote
        )

        estado_fisico_antes = (
            self.obtener_estado_fisico_reasignacion()
        )

        operacion, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            uuid4()
        )

        self.assertTrue(creada)

        cantidades = {
            traslado.destino.lote_id: traslado.cantidad
            for traslado in operacion.detalles.all()
        }

        self.assertEqual(
            cantidades,
            {
                temprano.pk: Decimal('20.000'),
                posterior.pk: Decimal('60.000')
            }
        )

        self.assertFalse(
            reserva.detalles.filter(
                lote=ultimo
            ).exists()
        )

        origen.refresh_from_db()

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('80.000')
        )

        self.assertEqual(
            reserva.detalles.count(),
            3
        )

        self.assertEqual(
            self.obtener_estado_fisico_reasignacion(),
            estado_fisico_antes
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=320,
            reservada=80,
            disponible=140
        )

        print('\nD6-90: OK. Reasignacion distribuida respetando FEFO.')

    # =================================================
    # D6-91: DESTINO PREVIAMENTE RESERVADO
    # =================================================

    def test_D6_91_reasignacion_destino_existente(self):

        pedido, reserva, origen, destino = (
            self.preparar_auditoria_reasignacion()
        )

        self.assertEqual(
            origen.cantidad,
            Decimal('20.000')
        )

        self.assertEqual(
            destino.cantidad,
            Decimal('60.000')
        )

        destino_original_id = destino.pk

        self.vencer_lote_prueba(
            origen.lote
        )

        estado_fisico_antes = (
            self.obtener_estado_fisico_reasignacion()
        )

        operacion, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            uuid4()
        )

        self.assertTrue(creada)

        origen.refresh_from_db()

        destino.refresh_from_db()

        self.assertEqual(
            reserva.detalles.count(),
            2
        )

        self.assertEqual(
            destino.pk,
            destino_original_id
        )

        self.assertEqual(
            destino.cantidad,
            Decimal('80.000')
        )

        self.assertEqual(
            destino.cantidad_pendiente,
            Decimal('80.000')
        )

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('20.000')
        )

        self.assertEqual(
            operacion.detalles.get().destino_id,
            destino_original_id
        )

        self.assertEqual(
            self.obtener_estado_fisico_reasignacion(),
            estado_fisico_antes
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=120,
            reservada=80,
            disponible=20
        )

        print('\nD6-91: OK. Asignacion existente actualizada sin duplicados.')

    # =================================================
    # D6-92: CONSERVAR CONSUMOS Y CANCELACIONES
    # =================================================

    def test_D6_92_reasignacion_consumo_cancelacion(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=3
            )
        )

        primera, segunda, tercera = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [tercera]
        )

        self.assertTrue(creada)

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud
        )

        self.assertTrue(modificada)

        origen = reserva.detalles.get(
            lote=self.lote
        )

        self.assertEqual(
            origen.cantidad_consumida,
            Decimal('30.000')
        )

        self.assertEqual(
            origen.cantidad_liberada,
            Decimal('30.000')
        )

        self.assertEqual(
            origen.cantidad_pendiente,
            Decimal('30.000')
        )

        lote_destino = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-PARCIAL-001',
            cantidad=100,
            dias_caducidad=60
        )

        self.vencer_lote_prueba(
            self.lote
        )

        estado_fisico_antes = (
            self.obtener_estado_fisico_reasignacion()
        )

        movimiento_original = (
            MovimientoInventario.objects.filter(
                preparacion=primera
            ).values().get()
        )

        operacion, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            uuid4()
        )

        self.assertTrue(creada)

        origen.refresh_from_db()

        destino = reserva.detalles.get(
            lote=lote_destino
        )

        self.assertEqual(
            origen.cantidad_consumida,
            Decimal('30.000')
        )

        self.assertEqual(
            origen.cantidad_liberada,
            Decimal('30.000')
        )

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('30.000')
        )

        self.assertEqual(
            origen.cantidad_pendiente,
            self.CERO
        )

        self.assertEqual(
            destino.cantidad_pendiente,
            Decimal('30.000')
        )

        self.assertEqual(
            operacion.detalles.get().cantidad,
            Decimal('30.000')
        )

        self.assertEqual(
            self.obtener_estado_fisico_reasignacion(),
            estado_fisico_antes
        )

        # Continuar las preparaciones activas.

        self.verificar_accion_cocina_ok(
            primera,
            'finalizar',
            cocinero
        )

        self.verificar_accion_cocina_ok(
            segunda,
            'iniciar',
            cocinero
        )

        self.verificar_accion_cocina_ok(
            segunda,
            'finalizar',
            cocinero
        )

        reserva.refresh_from_db()

        pedido.refresh_from_db()

        tercera.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertTrue(tercera.cancelada)

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=primera
            ).values().get(),
            movimiento_original
        )

        self.assertEqual(
            MovimientoInventario.objects.get(
                preparacion=segunda
            ).lote_id,
            lote_destino.pk
        )

        self.assertFalse(
            MovimientoInventario.objects.filter(
                preparacion=tercera
            ).exists()
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=140,
            reservada=0,
            disponible=70
        )

        print('\nD6-92: OK. Consumos, cancelaciones y entrega conservados.')

    # =================================================
    # D6-93: MERCANCIA ALTERNATIVA INSUFICIENTE
    # =================================================

    def test_D6_93_reasignacion_insuficiente(self):

        pedido, reserva, origen, destino = (
            self.preparar_auditoria_reasignacion()
        )

        self.vencer_lote_prueba(
            origen.lote
        )

        self.vencer_lote_prueba(
            destino.lote
        )

        self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-INSUFICIENTE',
            cantidad=50,
            dias_caducidad=60
        )

        estado_antes = self.obtener_estado_reasignaciones()

        with self.assertRaisesRegex(
            ErrorReasignacion,
            'suficiente mercancía vigente'
        ):

            self.ejecutar_reasignacion_prueba(
                pedido,
                uuid4()
            )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        self.assertFalse(
            reserva.reasignaciones.exists()
        )

        self.assertEqual(
            reserva.detalles.count(),
            2
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=170,
            reservada=80,
            disponible=50,
            reservada_vencida=80
        )

        print('\nD6-93: OK. Insuficiencia sin traslados parciales.')

    # =================================================
    # D6-94: PERMISOS Y ESTADOS
    # =================================================

    def test_D6_94_reasignacion_validaciones(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        estado_antes = self.obtener_estado_reasignaciones()

        for usuario in (
            pedido.cajero,
            cocinero,
            None
        ):

            with self.assertRaises(ErrorReasignacion):

                reasignar_lotes_vencidos(
                    pedido.pk,
                    usuario,
                    uuid4(),
                    'Solicitud sin permiso.'
                )

        for clave in (
            None,
            '',
            'uuid-invalido',
            True
        ):

            with self.assertRaises(ErrorReasignacion):

                reasignar_lotes_vencidos(
                    pedido.pk,
                    self.administrador,
                    clave,
                    'Clave inválida.'
                )

        for motivo in (
            '',
            '   ',
            'x'*256
        ):

            with self.assertRaises(ErrorReasignacion):

                reasignar_lotes_vencidos(
                    pedido.pk,
                    self.administrador,
                    uuid4(),
                    motivo
                )

        # El pedido existe, pero no tiene
        # mercancía reservada vencida.

        with self.assertRaisesRegex(
            ErrorReasignacion,
            'lotes vencidos'
        ):

            self.ejecutar_reasignacion_prueba(
                pedido,
                uuid4()
            )

        with self.assertRaises(ErrorReasignacion):

            reasignar_lotes_vencidos(
                999999999,
                self.administrador,
                uuid4(),
                'Pedido inexistente.'
            )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        # Crear un segundo pedido sin confirmar su pago.

        self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-PAGO-PENDIENTE',
            cantidad=100,
            dias_caducidad=60
        )

        pendiente = self.crear_pedido()

        reserva_pendiente, creada = reservar_inventario_pedido(
            pendiente.pk
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_reasignaciones()

        with self.assertRaises(ErrorReasignacion):

            self.ejecutar_reasignacion_prueba(
                pendiente,
                uuid4()
            )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        self.assertEqual(
            reserva_pendiente.estado,
            ReservaInventario.Estado.PENDIENTE
        )

        self.assertEqual(
            ReasignacionReservaInventario.objects.count(),
            0
        )

        print('\nD6-94: OK. Permisos, UUID, motivos y estados protegidos.')

    # =================================================
    # D6-95: REINTENTOS IDEMPOTENTES
    # =================================================

    def test_D6_95_reasignacion_idempotente(self):

        pedido, reserva, preparaciones, origen, lote_destino = (
            self.preparar_reasignacion_real()
        )

        clave = uuid4()

        operacion, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            clave
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_reasignaciones()

        repetida, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            clave
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            operacion.pk
        )

        with self.assertRaisesRegex(
            ErrorReasignacion,
            'datos diferentes'
        ):

            self.ejecutar_reasignacion_prueba(
                pedido,
                clave,
                motivo='Cambiar el motivo de la operación.'
            )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        # Otro pedido no puede reutilizar el UUID.

        self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-OTRO-PEDIDO',
            cantidad=100,
            dias_caducidad=90
        )

        otro_pedido = self.crear_pedido()

        otra_reserva, creada = reservar_inventario_pedido(
            otro_pedido.pk
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_reasignaciones()

        with self.assertRaisesRegex(
            ErrorReasignacion,
            'datos diferentes'
        ):

            self.ejecutar_reasignacion_prueba(
                otro_pedido,
                clave
            )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        # Completar el pedido original y volver a
        # consultar el resultado de la operacion.

        self.completar_preparaciones_prueba(
            preparaciones
        )

        reserva.refresh_from_db()

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        estado_antes = self.obtener_estado_reasignaciones()

        repetida, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            clave
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            operacion.pk
        )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        self.assertEqual(
            ReasignacionReservaInventario.objects.count(),
            1
        )

        self.assertEqual(
            DetalleReasignacionReserva.objects.count(),
            1
        )

        print('\nD6-95: OK. Reintentos y UUID conflictivos protegidos.')

    # =================================================
    # D6-96: AUDITORIA INCONSISTENTE
    # =================================================

    def test_D6_96_reasignacion_auditoria_inconsistente(self):

        pedido, reserva, preparaciones, origen, lote_destino = (
            self.preparar_reasignacion_real()
        )

        operacion, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            uuid4()
        )

        self.assertTrue(creada)

        # Simular una corrupcion del contador.
        # Exclusivamente en la base temporal.

        DetalleReservaInventario.objects.filter(
            pk=origen.pk
        ).update(
            cantidad_reasignada=Decimal('79.000')
        )

        origen.refresh_from_db()

        self.assertEqual(
            operacion.detalles.get().cantidad,
            Decimal('80.000')
        )

        estado_antes = self.obtener_estado_reasignaciones()

        with self.assertRaisesRegex(
            ErrorReasignacion,
            'auditoría'
        ):

            self.ejecutar_reasignacion_prueba(
                pedido,
                uuid4()
            )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        self.assertEqual(
            ReasignacionReservaInventario.objects.count(),
            1
        )

        print('\nD6-96: OK. Inconsistencia de auditoria detectada.')

    # =================================================
    # D6-97: ROLLBACK DE REASIGNACION
    # =================================================

    def test_D6_97_reasignacion_rollback(self):

        pedido, reserva, preparaciones, origen, lote_destino = (
            self.preparar_reasignacion_real()
        )

        clave = uuid4()

        estado_antes = self.obtener_estado_reasignaciones()

        guardar_original = DetalleReasignacionReserva.save

        def guardar_y_fallar(instancia, *args, **kwargs):

            guardar_original(
                instancia,
                *args,
                **kwargs
            )

            origen_actual = (
                DetalleReservaInventario.objects.get(
                    pk=origen.pk
                )
            )

            self.assertEqual(
                origen_actual.cantidad_reasignada,
                Decimal('80.000')
            )

            self.assertTrue(
                reserva.detalles.filter(
                    lote=lote_destino
                ).exists()
            )

            raise RuntimeError(
                'Fallo simulado al registrar traslado'
            )

        with patch.object(
            DetalleReasignacionReserva,
            'save',
            new=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado al registrar traslado'
            ):

                self.ejecutar_reasignacion_prueba(
                    pedido,
                    clave
                )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        self.assertFalse(
            reserva.reasignaciones.exists()
        )

        self.assertEqual(
            reserva.detalles.count(),
            1
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=200,
            reservada=80,
            disponible=100,
            reservada_vencida=80
        )

        # El UUID vuelve a estar disponible porque
        # toda la transaccion fue revertida.

        operacion, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            clave
        )

        self.assertTrue(creada)

        self.assertEqual(
            operacion.detalles.count(),
            1
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=200,
            reservada=80,
            disponible=20
        )

        print('\nD6-97: OK. Rollback completo y reintento exitoso.')


    # =================================================
    # D6-98: MISMO UUID SIMULTANEO
    # =================================================

    def test_D6_98_reasignacion_concurrente_uuid(self):

        pedido, reserva, preparaciones, origen, lote_destino = (
            self.preparar_reasignacion_real()
        )

        clave = uuid4()

        estado_fisico_antes = (
            self.obtener_estado_fisico_reasignacion()
        )

        def reasignar():

            operacion, creada = self.ejecutar_reasignacion_prueba(
                pedido,
                clave
            )

            return (
                operacion.pk,
                creada
            )

        primero, segundo = self.ejecutar_simultaneamente(
            reasignar,
            reasignar
        )

        self.assertEqual(
            primero[0],
            segundo[0]
        )

        self.assertCountEqual(
            [primero[1], segundo[1]],
            [True, False]
        )

        self.assertEqual(
            reserva.reasignaciones.count(),
            1
        )

        self.assertEqual(
            DetalleReasignacionReserva.objects.count(),
            1
        )

        origen.refresh_from_db()

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('80.000')
        )

        destino = reserva.detalles.get(
            lote=lote_destino
        )

        self.assertEqual(
            destino.cantidad,
            Decimal('80.000')
        )

        self.assertEqual(
            self.obtener_estado_fisico_reasignacion(),
            estado_fisico_antes
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=200,
            reservada=80,
            disponible=20
        )

        print('\nD6-98: OK. Reasignacion simultanea sin duplicados.')

        print(
            'Resultados:',
            primero,
            segundo
        )

    # =================================================
    # D6-99: REASIGNACION VS NUEVA RESERVA
    # =================================================

    def test_D6_99_reasignacion_vs_reserva(self):

        pedido, reserva, preparaciones, origen, lote_destino = (
            self.preparar_reasignacion_real()
        )

        otro_pedido = self.crear_pedido()

        clave = uuid4()

        movimientos_antes = list(
            MovimientoInventario.objects.order_by(
                'pk'
            ).values()
        )

        lotes_antes = list(
            LoteInventario.objects.order_by(
                'pk'
            ).values()
        )

        def reasignar():

            try:

                operacion, creada = self.ejecutar_reasignacion_prueba(
                    pedido,
                    clave
                )

                return (
                    'aceptada',
                    operacion.pk
                )

            except ErrorReasignacion as error:

                return (
                    'rechazada',
                    str(error)
                )

        def reservar():

            try:

                nueva, creada = reservar_inventario_pedido(
                    otro_pedido.pk
                )

                return (
                    'aceptada',
                    nueva.pk
                )

            except ErrorReserva as error:

                return (
                    'rechazada',
                    str(error)
                )

        resultado_reasignacion, resultado_reserva = (
            self.ejecutar_simultaneamente(
                reasignar,
                reservar
            )
        )

        self.assertCountEqual(
            [
                resultado_reasignacion[0],
                resultado_reserva[0]
            ],
            [
                'aceptada',
                'rechazada'
            ]
        )

        origen.refresh_from_db()

        if resultado_reasignacion[0] == 'aceptada':

            # La reasignacion obtuvo primero
            # los 80 gramos del lote vigente.

            self.assertEqual(
                origen.cantidad_reasignada,
                Decimal('80.000')
            )

            self.assertFalse(
                ReservaInventario.objects.filter(
                    pedido=otro_pedido
                ).exists()
            )

            self.assertEqual(
                reserva.reasignaciones.count(),
                1
            )

            self.verificar_disponibilidad_reasignacion(
                fisica=200,
                reservada=80,
                disponible=20
            )

        else:

            # El nuevo pedido obtuvo primero
            # los 80 gramos del lote vigente.

            self.assertEqual(
                origen.cantidad_reasignada,
                self.CERO
            )

            self.assertEqual(
                origen.cantidad_pendiente,
                Decimal('80.000')
            )

            nueva_reserva = ReservaInventario.objects.get(
                pedido=otro_pedido
            )

            self.assertEqual(
                nueva_reserva.detalles.get(
                    lote=lote_destino
                ).cantidad_pendiente,
                Decimal('80.000')
            )

            self.assertFalse(
                reserva.reasignaciones.exists()
            )

            self.verificar_disponibilidad_reasignacion(
                fisica=200,
                reservada=160,
                disponible=20,
                reservada_vencida=80
            )

        with transaction.atomic():

            self.assertEqual(
                obtener_cantidad_comprometida_lote(
                    lote_destino.pk
                ),
                Decimal('80.000')
            )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by(
                    'pk'
                ).values()
            ),
            movimientos_antes
        )

        self.assertEqual(
            list(
                LoteInventario.objects.order_by(
                    'pk'
                ).values()
            ),
            lotes_antes
        )

        print('\nD6-99: OK. Concurrencia sin comprometer dos veces el inventario.')

        print(
            'Reasignacion:',
            resultado_reasignacion
        )

        print(
            'Nueva reserva:',
            resultado_reserva
        )

    # =================================================
    # D6-100: REASIGNACIONES SUCESIVAS
    # =================================================

    def test_D6_100_reasignaciones_sucesivas(self):

        pedido, reserva, preparaciones, origen, lote_destino = (
            self.preparar_reasignacion_real()
        )

        primera_clave = uuid4()

        primera, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            primera_clave
        )

        self.assertTrue(creada)

        traslado_original = (
            primera.detalles.values().get()
        )

        intermedia = reserva.detalles.get(
            lote=lote_destino
        )

        lote_final = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REASIG-FINAL-001',
            cantidad=100,
            dias_caducidad=90
        )

        self.vencer_lote_prueba(
            lote_destino
        )

        estado_fisico_antes = (
            self.obtener_estado_fisico_reasignacion()
        )

        segunda_clave = uuid4()

        segunda, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            segunda_clave
        )

        self.assertTrue(creada)

        self.assertNotEqual(
            primera.pk,
            segunda.pk
        )

        origen.refresh_from_db()

        intermedia.refresh_from_db()

        destino_final = reserva.detalles.get(
            lote=lote_final
        )

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('80.000')
        )

        self.assertEqual(
            intermedia.cantidad_reasignada,
            Decimal('80.000')
        )

        self.assertEqual(
            destino_final.cantidad_pendiente,
            Decimal('80.000')
        )

        self.assertEqual(
            origen.cantidad_pendiente,
            self.CERO
        )

        self.assertEqual(
            intermedia.cantidad_pendiente,
            self.CERO
        )

        self.assertEqual(
            primera.detalles.values().get(),
            traslado_original
        )

        self.assertEqual(
            segunda.detalles.get().origen_id,
            intermedia.pk
        )

        self.assertEqual(
            segunda.detalles.get().destino_id,
            destino_final.pk
        )

        self.assertEqual(
            reserva.reasignaciones.count(),
            2
        )

        self.assertEqual(
            reserva.detalles.count(),
            3
        )

        self.assertEqual(
            sum(
                asignacion.cantidad_neta
                for asignacion in reserva.detalles.all()
            ),
            Decimal('80.000')
        )

        self.assertEqual(
            self.obtener_estado_fisico_reasignacion(),
            estado_fisico_antes
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=300,
            reservada=80,
            disponible=20
        )

        estado_antes = self.obtener_estado_reasignaciones()

        repetida, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            primera_clave
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            primera.pk
        )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        print('\nD6-100: OK. Reasignaciones sucesivas con trazabilidad completa.')

    # =================================================
    # D.6.4.4.1: REGISTRO DE INCIDENCIAS
    # =================================================

    def preparar_incidencia_prueba(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        preparacion = preparaciones[0]

        self.verificar_accion_cocina_ok(
            preparacion,
            'iniciar',
            cocinero
        )

        pedido.refresh_from_db()
        reserva.refresh_from_db()
        preparacion.refresh_from_db()

        return (
            pedido,
            reserva,
            preparacion,
            cocinero
        )

    def reportar_incidencia_prueba(
        self,
        preparacion,
        cocinero,
        clave=None,
        tipo='derrame',
        descripcion='La bebida se derramó durante su preparación.'
    ):

        return reportar_incidencia_preparacion(
            preparacion_id=preparacion.pk,
            usuario=cocinero,
            clave_operacion=clave or uuid4(),
            tipo=tipo,
            descripcion=descripcion
        )

    def obtener_estado_incidencias(self):

        estado = self.obtener_estado_reasignaciones()

        estado['IncidenciaPreparacion'] = list(
            IncidenciaPreparacion.objects.order_by(
                'pk'
            ).values()
        )

        return estado   

    # =================================================
    # D6-101: REGISTRO DE INCIDENCIA
    # =================================================

    def test_D6_101_registrar_incidencia(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        estado_antes = self.obtener_estado_reasignaciones()

        clave = uuid4()

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero,
            clave=clave
        )

        self.assertTrue(creada)

        self.assertEqual(
            incidencia.preparacion_id,
            preparacion.pk
        )

        self.assertEqual(
            incidencia.reportante_id,
            cocinero.pk
        )

        self.assertEqual(
            incidencia.clave_operacion,
            clave
        )

        self.assertEqual(
            incidencia.tipo,
            IncidenciaPreparacion.Tipo.DERRAME
        )

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        self.assertIsNone(
            incidencia.administrador_id
        )

        self.assertIsNone(
            incidencia.fecha_resolucion
        )

        self.assertIsNotNone(
            incidencia.fecha_reporte
        )

        self.assertEqual(
            incidencia.resolucion,
            ''
        )

        self.assertEqual(
            incidencia.destino_producto,
            ''
        )

        self.assertEqual(
            preparacion.incidencias.count(),
            1
        )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-101: OK. Incidencia registrada sin duplicar consumo.')

    # =================================================
    # D6-102: INCIDENCIA EN PRODUCTO TERMINADO
    # =================================================

    def test_D6_102_incidencia_producto_listo(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        self.verificar_accion_cocina_ok(
            preparacion,
            'finalizar',
            cocinero
        )

        pedido.refresh_from_db()
        preparacion.refresh_from_db()
        reserva.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            preparacion.estado,
            Preparacion.Estado.LISTO
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        estado_antes = self.obtener_estado_reasignaciones()

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero,
            tipo='preparacion_incorrecta',
            descripcion='Se detectó un error antes de entregar el producto.'
        )

        self.assertTrue(creada)

        self.assertEqual(
            incidencia.tipo,
            IncidenciaPreparacion.Tipo.PREPARACION_INCORRECTA
        )

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-102: OK. Incidencia de producto terminado registrada.')

    # =================================================
    # D6-103: PERMISOS Y VALIDACIONES
    # =================================================

    def test_D6_103_incidencia_validaciones(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        preparacion = preparaciones[0]

        estado_antes = self.obtener_estado_incidencias()

        # No reportar incidencias antes de iniciar.

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_prueba(
                preparacion,
                cocinero
            )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        self.verificar_accion_cocina_ok(
            preparacion,
            'iniciar',
            cocinero
        )

        User = get_user_model()

        otro_cocinero = User.objects.create_user(
            username='cocinero_ajeno_incidencia',
            password='ClavePrueba2026!'
        )

        otro_cocinero.groups.add(
            cocinero.groups.get(name='cocinero')
        )

        estado_antes = self.obtener_estado_incidencias()

        # Solamente el cocinero responsable.

        for usuario in (
            self.administrador,
            pedido.cajero,
            otro_cocinero,
            None
        ):

            with self.assertRaises(ErrorIncidencia):

                self.reportar_incidencia_prueba(
                    preparacion,
                    usuario
                )

        for clave in (
            None,
            '',
            True,
            'uuid-invalido'
        ):

            with self.assertRaises(ErrorIncidencia):

                reportar_incidencia_preparacion(
                    preparacion.pk,
                    cocinero,
                    clave,
                    'derrame',
                    'Descripción válida.'
                )

        for tipo in (
            '',
            'inexistente',
            None
        ):

            with self.assertRaises(ErrorIncidencia):

                self.reportar_incidencia_prueba(
                    preparacion,
                    cocinero,
                    tipo=tipo
                )

        for descripcion in (
            '',
            '   ',
            'x'*501,
            None
        ):

            with self.assertRaises(ErrorIncidencia):

                self.reportar_incidencia_prueba(
                    preparacion,
                    cocinero,
                    descripcion=descripcion
                )

        with self.assertRaises(ErrorIncidencia):

            reportar_incidencia_preparacion(
                999999999,
                cocinero,
                uuid4(),
                'derrame',
                'Preparación inexistente.'
            )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        self.assertEqual(
            IncidenciaPreparacion.objects.count(),
            0
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-103: OK. Permisos y datos de incidencia protegidos.')

    # =================================================
    # D6-104: IDEMPOTENCIA Y DUPLICADOS
    # =================================================

    def test_D6_104_incidencia_idempotente(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        clave = uuid4()

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero,
            clave=clave
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_incidencias()

        repetida, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero,
            clave=clave
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            incidencia.pk
        )

        # Mismo UUID con una descripcion diferente.

        with self.assertRaisesRegex(
            ErrorIncidencia,
            'datos diferentes'
        ):

            self.reportar_incidencia_prueba(
                preparacion,
                cocinero,
                clave=clave,
                descripcion='Cambiar la descripción original.'
            )

        # Mismo UUID con otro tipo de incidencia.

        with self.assertRaisesRegex(
            ErrorIncidencia,
            'datos diferentes'
        ):

            self.reportar_incidencia_prueba(
                preparacion,
                cocinero,
                clave=clave,
                tipo='equipo'
            )

        # Otro UUID no permite crear una segunda
        # incidencia mientras exista una pendiente.

        with self.assertRaisesRegex(
            ErrorIncidencia,
            'incidencia pendiente'
        ):

            self.reportar_incidencia_prueba(
                preparacion,
                cocinero,
                clave=uuid4()
            )

        self.assertEqual(
            IncidenciaPreparacion.objects.count(),
            1
        )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        print('\nD6-104: OK. Reintentos y duplicados protegidos.')

    # =================================================
    # D6-105: RESTRICCIONES Y TRAZABILIDAD
    # =================================================

    def test_D6_105_incidencia_restricciones(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_incidencias()

        # No permitir tipos desconocidos ni resoluciones
        # administrativas incompletas.

        casos_invalidos = [
            {
                'tipo': 'tipo_inexistente'
            },
            {
                'estado': 'estado_inexistente'
            },
            {
                'estado': IncidenciaPreparacion.Estado.RESUELTA
            },
            {
                'administrador_id': self.administrador.pk
            },
            {
                'resolucion': IncidenciaPreparacion.Resolucion.REPETIR
            },
            {
                'motivo_resolucion': 'Resolución sin autorización.'
            }
        ]

        for datos in casos_invalidos:

            with self.assertRaises(IntegrityError):

                with transaction.atomic():

                    IncidenciaPreparacion.objects.filter(
                        pk=incidencia.pk
                    ).update(**datos)

        # La clave UUID debe ser unica en la base de datos.

        with self.assertRaises(IntegrityError):

            with transaction.atomic():

                IncidenciaPreparacion.objects.create(
                    preparacion=preparacion,
                    reportante=cocinero,
                    clave_operacion=incidencia.clave_operacion,
                    tipo='derrame',
                    descripcion='Intento duplicado.'
                )

        # Proteger la referencia historica de la preparacion.

        with self.assertRaises(ProtectedError) as error:

            preparacion.delete()

        self.assertIn(
            incidencia,
            error.exception.protected_objects
        )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        print('\nD6-105: OK. Restricciones y trazabilidad protegidas.')

    # =================================================
    # D6-106: ROLLBACK DE INCIDENCIA
    # =================================================

    def test_D6_106_incidencia_rollback(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        clave = uuid4()

        estado_antes = self.obtener_estado_incidencias()

        guardar_original = IncidenciaPreparacion.save

        def guardar_y_fallar(instancia, *args, **kwargs):

            guardar_original(
                instancia,
                *args,
                **kwargs
            )

            self.assertTrue(
                IncidenciaPreparacion.objects.filter(
                    clave_operacion=clave
                ).exists()
            )

            raise RuntimeError(
                'Fallo simulado al registrar incidencia'
            )

        with patch.object(
            IncidenciaPreparacion,
            'save',
            new=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado al registrar incidencia'
            ):

                self.reportar_incidencia_prueba(
                    preparacion,
                    cocinero,
                    clave=clave
                )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        self.assertFalse(
            IncidenciaPreparacion.objects.filter(
                clave_operacion=clave
            ).exists()
        )

        # Reintentar utilizando la misma clave.

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero,
            clave=clave
        )

        self.assertTrue(creada)

        self.assertEqual(
            IncidenciaPreparacion.objects.count(),
            1
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-106: OK. Rollback completo y reintento correcto.')

    # =================================================
    # D6-107: INCIDENCIAS CONCURRENTES
    # =================================================

    def test_D6_107_incidencia_concurrente(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        clave = uuid4()

        estado_antes = self.obtener_estado_reasignaciones()

        def reportar():

            User = get_user_model()

            usuario = User.objects.get(
                pk=cocinero.pk
            )

            incidencia, creada = self.reportar_incidencia_prueba(
                preparacion,
                usuario,
                clave=clave
            )

            return (
                incidencia.pk,
                creada
            )

        primero, segundo = self.ejecutar_simultaneamente(
            reportar,
            reportar
        )

        self.assertEqual(
            primero[0],
            segundo[0]
        )

        self.assertCountEqual(
            [
                primero[1],
                segundo[1]
            ],
            [
                True,
                False
            ]
        )

        self.assertEqual(
            IncidenciaPreparacion.objects.filter(
                preparacion=preparacion,
                estado=IncidenciaPreparacion.Estado.PENDIENTE
            ).count(),
            1
        )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-107: OK. Incidencias simultaneas sin duplicados.')

        print(
            'Resultados:',
            primero,
            segundo
        )

    # =================================================
    # D6-108: PREPARACIONES CANCELADAS Y ENTREGADAS
    # =================================================

    def test_D6_108_incidencia_pedido_no_permitido(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [primera]
        )

        self.assertTrue(creada)

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud,
            destinos={
                str(primera.pk): (
                    'Producto cancelado durante su preparación.'
                )
            }
        )

        self.assertTrue(modificada)

        primera.refresh_from_db()

        self.assertTrue(
            primera.cancelada
        )

        self.verificar_accion_cocina_ok(
            segunda,
            'iniciar',
            cocinero
        )

        estado_antes = self.obtener_estado_incidencias()

        # No reportar una incidencia nueva sobre
        # una unidad que ya fue cancelada.

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_prueba(
                primera,
                cocinero
            )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        # Finalizar y entregar la unidad restante.

        self.verificar_accion_cocina_ok(
            segunda,
            'finalizar',
            cocinero
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        estado_antes = self.obtener_estado_incidencias()

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_prueba(
                segunda,
                cocinero
            )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        self.assertEqual(
            IncidenciaPreparacion.objects.count(),
            0
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-108: OK. Preparaciones canceladas y entregadas protegidas.')

    # =================================================
    # D.6.4.4.2: BLOQUEOS Y RESOLUCION DE INCIDENCIAS
    # =================================================

    def preparar_incidencia_equipo_prueba(self, finalizar=False):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        if finalizar:

            self.verificar_accion_cocina_ok(
                preparacion,
                'finalizar',
                cocinero
            )

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero,
            tipo='equipo',
            descripcion='Fallo del equipo sin afectar el producto.'
        )

        self.assertTrue(creada)

        pedido.refresh_from_db()
        preparacion.refresh_from_db()
        reserva.refresh_from_db()

        return (
            pedido,
            reserva,
            preparacion,
            cocinero,
            incidencia
        )

    def autorizar_continuacion_prueba(self, incidencia):

        return resolver_incidencia_continuar(
            incidencia_id=incidencia.pk,
            administrador=self.administrador,
            motivo_resolucion='Producto inspeccionado y apto para continuar.',
            producto_apto=True
        )

    def verificar_incidencia_resuelta(
        self,
        incidencia,
        resolucion,
        destino=''
    ):

        incidencia.refresh_from_db()

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.RESUELTA
        )

        self.assertEqual(
            incidencia.resolucion,
            resolucion
        )

        self.assertEqual(
            incidencia.administrador_id,
            self.administrador.pk
        )

        self.assertIsNotNone(
            incidencia.fecha_resolucion
        )

        self.assertGreaterEqual(
            incidencia.fecha_resolucion,
            incidencia.fecha_reporte
        )

        self.assertTrue(
            incidencia.motivo_resolucion
        )

        self.assertEqual(
            incidencia.destino_producto,
            destino
        )

    # =================================================
    # D6-109: BLOQUEAR ACCIONES DE COCINA
    # =================================================

    def test_D6_109_bloqueo_cocina_incidencia(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_incidencias()

        for accion in ('iniciar', 'finalizar'):

            respuesta = self.ejecutar_accion_cocina(
                preparacion.pk,
                accion,
                cocinero
            )

            self.assertEqual(
                respuesta.status_code,
                409,
                respuesta.content.decode()
            )

            self.assertEqual(
                respuesta.json()['code'],
                'incidencia_pendiente'
            )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        preparacion.refresh_from_db()

        self.assertEqual(
            preparacion.estado,
            Preparacion.Estado.PREPARACION
        )

        self.assertIsNone(
            preparacion.fecha_fin
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-109: OK. Preparacion con incidencia bloqueada.')

    # =================================================
    # D6-110: CONTINUAR OTRAS PREPARACIONES
    # =================================================

    def test_D6_110_otras_unidades_sin_bloqueo(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            primera,
            cocinero
        )

        self.assertTrue(creada)

        for accion in ('iniciar', 'finalizar'):

            self.verificar_accion_cocina_ok(
                segunda,
                accion,
                cocinero
            )

        primera.refresh_from_db()
        segunda.refresh_from_db()
        pedido.refresh_from_db()

        self.assertEqual(
            primera.estado,
            Preparacion.Estado.PREPARACION
        )

        self.assertEqual(
            segunda.estado,
            Preparacion.Estado.LISTO
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=primera
            ).count(),
            1
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=segunda
            ).count(),
            1
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-110: OK. Las unidades no afectadas continuan normalmente.')

    # =================================================
    # D6-111: BLOQUEAR ENTREGA
    # =================================================

    def test_D6_111_bloqueo_entrega_incidencia(self):

        pedido, reserva, preparacion, cocinero, incidencia = (
            self.preparar_incidencia_equipo_prueba(
                finalizar=True
            )
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        estado_antes = self.obtener_estado_incidencias()

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertIn(
            'incidencia',
            str(respuesta.json()).casefold()
        )

        self.assertFalse(
            Entrega.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-111: OK. Entrega bloqueada aunque el pedido este listo.')

    # =================================================
    # D6-112: AUTORIZAR CONTINUACION
    # =================================================

    def test_D6_112_resolver_incidencia_continuar(self):

        pedido, reserva, preparacion, cocinero, incidencia = (
            self.preparar_incidencia_equipo_prueba(
                finalizar=True
            )
        )

        estado_antes = self.obtener_estado_reasignaciones()

        incidencia, modificada = (
            self.autorizar_continuacion_prueba(
                incidencia
            )
        )

        self.assertTrue(modificada)

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.CONTINUAR
        )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        # Reintentar la misma autorizacion.

        estado_antes = self.obtener_estado_incidencias()

        repetida, modificada = (
            self.autorizar_continuacion_prueba(
                incidencia
            )
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            incidencia.pk
        )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        # No cambiar una resolucion anterior.

        with self.assertRaises(ErrorIncidencia):

            resolver_incidencia_continuar(
                incidencia.pk,
                self.administrador,
                'Cambiar la resolución original.',
                producto_apto=True
            )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        # El pedido ya puede entregarse.

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        # Conservar idempotencia incluso despues de entregar.

        estado_antes = self.obtener_estado_incidencias()

        repetida, modificada = (
            self.autorizar_continuacion_prueba(
                incidencia
            )
        )

        self.assertFalse(modificada)

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-112: OK. Continuacion autorizada sin duplicar operaciones.')

    # =================================================
    # D6-113: PERMISOS Y SEGURIDAD DEL PRODUCTO
    # =================================================

    def test_D6_113_validaciones_resolucion_incidencia(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero,
            tipo='contaminacion',
            descripcion='Producto contaminado.'
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_incidencias()

        for usuario in (
            cocinero,
            pedido.cajero,
            None
        ):

            with self.assertRaises(ErrorIncidencia):

                resolver_incidencia_continuar(
                    incidencia.pk,
                    usuario,
                    'Autorización sin permiso.',
                    producto_apto=True
                )

        # Incluso un administrador debe rechazar
        # la continuacion de un producto contaminado.

        with self.assertRaisesRegex(
            ErrorIncidencia,
            'no permite continuar'
        ):

            self.autorizar_continuacion_prueba(
                incidencia
            )

        for confirmacion in (
            False,
            None,
            1,
            'true'
        ):

            with self.assertRaisesRegex(
                ErrorIncidencia,
                'confirmar expresamente'
            ):

                resolver_incidencia_continuar(
                    incidencia.pk,
                    self.administrador,
                    'Motivo de prueba.',
                    producto_apto=confirmacion
                )

        for motivo in (
            '',
            '   ',
            'x'*501,
            None
        ):

            with self.assertRaises(ErrorIncidencia):

                resolver_incidencia_continuar(
                    incidencia.pk,
                    self.administrador,
                    motivo,
                    producto_apto=True
                )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        incidencia.refresh_from_db()

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-113: OK. Permisos y seguridad del producto protegidos.')

    # =================================================
    # D6-114: CANCELACION TOTAL CON INCIDENCIA
    # =================================================

    def test_D6_114_cancelacion_total_incidencia(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero
        )

        self.assertTrue(creada)

        movimientos_antes = list(
            MovimientoInventario.objects.order_by('pk').values()
        )

        solicitud, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'El cliente solicita cancelar el producto afectado.'
        )

        self.assertTrue(creada)

        incidencia.refresh_from_db()

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        destino = 'Bebida derramada; producto descartado.'

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos={
                    str(preparacion.pk): destino
                }
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.CANCELAR,
            destino
        )

        self.assertEqual(
            incidencia.motivo_resolucion,
            solicitud.motivo_resolucion
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by('pk').values()
            ),
            movimientos_antes
        )

        self.assertEqual(
            reserva.detalles.get().cantidad_consumida,
            Decimal('80.000')
        )

        self.assertEqual(
            reserva.detalles.get().cantidad_liberada,
            self.CERO
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        # Reintentar la cancelacion autorizada.

        estado_antes = self.obtener_estado_incidencias()

        repetida, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos={
                    str(preparacion.pk): destino
                }
            )
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            solicitud.pk
        )

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        print('\nD6-114: OK. Incidencia resuelta mediante cancelacion total.')

    # =================================================
    # D6-115: CANCELACION PARCIAL CON INCIDENCIA
    # =================================================

    def test_D6_115_cancelacion_parcial_incidencia(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            primera,
            cocinero
        )

        self.assertTrue(creada)

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [primera]
        )

        self.assertTrue(creada)

        # Rechazar la primera solicitud no debe
        # resolver automaticamente la incidencia.

        solicitud, modificada = resolver_cancelacion_parcial(
            solicitud.pk,
            self.administrador,
            False,
            'Se requiere una nueva revisión.'
        )

        self.assertTrue(modificada)

        incidencia.refresh_from_db()

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        primera.refresh_from_db()

        self.assertFalse(
            primera.cancelada
        )

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [primera]
        )

        self.assertTrue(creada)

        destino = 'Producto afectado descartado.'

        movimientos_antes = list(
            MovimientoInventario.objects.order_by('pk').values()
        )

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud,
            destinos={
                str(primera.pk): destino
            }
        )

        self.assertTrue(modificada)

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.CANCELAR,
            destino
        )

        primera.refresh_from_db()
        segunda.refresh_from_db()

        self.assertTrue(
            primera.cancelada
        )

        self.assertFalse(
            segunda.cancelada
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by('pk').values()
            ),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=70,
            reservada=30,
            disponible=40
        )

        # La segunda bebida puede terminarse y entregarse.

        for accion in ('iniciar', 'finalizar'):

            self.verificar_accion_cocina_ok(
                segunda,
                accion,
                cocinero
            )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            pedido.total,
            Decimal('100.00')
        )

        self.assertFalse(
            IncidenciaPreparacion.objects.filter(
                preparacion__detalle__pedido=pedido,
                estado=IncidenciaPreparacion.Estado.PENDIENTE
            ).exists()
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-115: OK. Cancelacion parcial resuelta y unidad restante entregada.')

    # =================================================
    # D6-116: ROLLBACK COMPLETO
    # =================================================

    def test_D6_116_rollback_resolucion_cancelacion(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            primera,
            cocinero
        )

        self.assertTrue(creada)

        solicitud, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'Cancelar el pedido afectado.'
        )

        self.assertTrue(creada)

        destinos = {
            str(primera.pk): 'Producto descartado.'
        }

        estado_antes = self.obtener_estado_incidencias()

        guardar_original = IncidenciaPreparacion.save

        def guardar_y_fallar(instancia, *args, **kwargs):

            guardar_original(
                instancia,
                *args,
                **kwargs
            )

            if (
                instancia.pk == incidencia.pk
                and instancia.estado == IncidenciaPreparacion.Estado.RESUELTA
            ):

                self.assertEqual(
                    Pedido.objects.get(
                        pk=pedido.pk
                    ).estado,
                    Pedido.Estado.CANCELADO
                )

                self.assertEqual(
                    reserva.detalles.get().cantidad_liberada,
                    Decimal('30.000')
                )

                raise RuntimeError(
                    'Fallo simulado al resolver incidencia'
                )

        with patch.object(
            IncidenciaPreparacion,
            'save',
            new=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado al resolver incidencia'
            ):

                self.aprobar_solicitud_cancelacion(
                    solicitud,
                    destinos=destinos
                )

        # Todas las escrituras deben revertirse.

        self.assertEqual(
            self.obtener_estado_incidencias(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=70,
            reservada=30,
            disponible=40
        )

        incidencia.refresh_from_db()
        solicitud.refresh_from_db()
        pedido.refresh_from_db()
        reserva.refresh_from_db()

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        self.assertEqual(
            solicitud.estado,
            SolicitudCancelacionPedido.Estado.PENDIENTE
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CONFIRMADA
        )

        # Reintentar despues de retirar el fallo simulado.

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos=destinos
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.CANCELAR,
            destinos[str(primera.pk)]
        )

        self.verificar_inventario(
            fisica=70,
            reservada=0,
            disponible=70
        )

        print('\nD6-116: OK. Rollback de incidencia, cancelacion y reserva.')


    # =================================================
    # D6-117: REPORTAR INCIDENCIA VS ENTREGAR
    # =================================================

    def test_D6_117_incidencia_vs_entrega_concurrente(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        self.verificar_accion_cocina_ok(
            preparacion,
            'finalizar',
            cocinero
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        clave = uuid4()

        movimientos_antes = list(
            MovimientoInventario.objects.order_by('pk').values()
        )

        def reportar():

            try:

                incidencia, creada = self.reportar_incidencia_prueba(
                    preparacion,
                    cocinero,
                    clave=clave
                )

                return (
                    'registrada',
                    incidencia.pk
                )

            except ErrorIncidencia as error:

                return (
                    'rechazada',
                    str(error)
                )

        def entregar():

            respuesta = self.ejecutar_entrega_prueba(
                pedido
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_reporte, resultado_entrega = (
            self.ejecutar_simultaneamente(
                reportar,
                entregar
            )
        )

        pedido.refresh_from_db()

        if resultado_reporte[0] == 'registrada':

            # El reporte obtuvo primero el bloqueo.

            self.assertEqual(
                resultado_entrega[0],
                409
            )

            self.assertIn(
                'incidencia',
                str(resultado_entrega[1]).casefold()
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.LISTO
            )

            self.assertEqual(
                IncidenciaPreparacion.objects.filter(
                    preparacion=preparacion,
                    estado=IncidenciaPreparacion.Estado.PENDIENTE
                ).count(),
                1
            )

            self.assertFalse(
                Entrega.objects.filter(
                    pedido=pedido
                ).exists()
            )

        else:

            # Entregas obtuvo primero el bloqueo.

            self.assertEqual(
                resultado_reporte[0],
                'rechazada'
            )

            self.assertEqual(
                resultado_entrega[0],
                201,
                resultado_entrega[1]
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.ENTREGADO
            )

            self.assertEqual(
                Entrega.objects.filter(
                    pedido=pedido
                ).count(),
                1
            )

            self.assertFalse(
                IncidenciaPreparacion.objects.filter(
                    preparacion=preparacion
                ).exists()
            )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by('pk').values()
            ),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-117: OK. Reporte y entrega concurrentes protegidos.')

        print(
            'Reporte:',
            resultado_reporte[0],
            '| Entrega:',
            resultado_entrega[0]
        )

    # =================================================
    # D6-118: RESOLUCION VS FINALIZACION
    # =================================================

    def test_D6_118_resolucion_vs_cocina_concurrente(self):

        pedido, reserva, preparacion, cocinero, incidencia = (
            self.preparar_incidencia_equipo_prueba()
        )

        movimientos_antes = list(
            MovimientoInventario.objects.order_by('pk').values()
        )

        def resolver():

            resolucion, modificada = (
                self.autorizar_continuacion_prueba(
                    incidencia
                )
            )

            return (
                resolucion.pk,
                modificada
            )

        def finalizar():

            respuesta = self.ejecutar_accion_cocina(
                preparacion.pk,
                'finalizar',
                cocinero
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_resolucion, resultado_cocina = (
            self.ejecutar_simultaneamente(
                resolver,
                finalizar
            )
        )

        self.assertEqual(
            resultado_resolucion[0],
            incidencia.pk
        )

        self.assertTrue(
            resultado_resolucion[1]
        )

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.CONTINUAR
        )

        self.assertIn(
            resultado_cocina[0],
            (200, 409),
            resultado_cocina[1]
        )

        preparacion.refresh_from_db()

        if resultado_cocina[0] == 409:

            # Cocina intento finalizar antes de
            # que se resolviera la incidencia.

            self.assertEqual(
                resultado_cocina[1]['code'],
                'incidencia_pendiente'
            )

            self.assertEqual(
                preparacion.estado,
                Preparacion.Estado.PREPARACION
            )

            # Ya puede reintentar la finalizacion.

            self.verificar_accion_cocina_ok(
                preparacion,
                'finalizar',
                cocinero
            )

        preparacion.refresh_from_db()
        pedido.refresh_from_db()
        reserva.refresh_from_db()

        self.assertEqual(
            preparacion.estado,
            Preparacion.Estado.LISTO
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertEqual(
            list(
                MovimientoInventario.objects.order_by('pk').values()
            ),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-118: OK. Resolucion administrativa y cocina sincronizadas.')

        print(
            'Resolucion:',
            resultado_resolucion[1],
            '| Cocina:',
            resultado_cocina[0]
        )

    # =================================================
    # D.6.4.4.3.1: MODELOS DE REPETICIONES
    # =================================================

    def preparar_repeticion_modelo_prueba(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero,
            tipo='derrame',
            descripcion='La bebida original se derramó.'
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_reasignaciones()

        # =============================================
        # SIMULACION EXCLUSIVA PARA PRUEBAS DEL MODELO
        #
        # Todavia no es el servicio operativo
        # de autorizacion de repeticiones.
        # =============================================

        with transaction.atomic():

            incidencia = registrar_resolucion_incidencia(
                incidencia=incidencia,
                administrador=self.administrador,
                resolucion=IncidenciaPreparacion.Resolucion.REPETIR,
                motivo='Se autoriza preparar nuevamente el producto.',
                destino_producto='Producto original descartado.'
            )

            repeticion = RepeticionPreparacion.objects.create(
                incidencia_origen=incidencia
            )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        return (
            pedido,
            reserva,
            preparacion,
            cocinero,
            incidencia,
            repeticion
        )

    def obtener_estado_repeticiones(self):

        estado = self.obtener_estado_incidencias()

        estado['RepeticionPreparacion'] = list(
            RepeticionPreparacion.objects.order_by(
                'pk'
            ).values()
        )

        return estado

    # =================================================
    # D6-119: CREAR REPETICION SIN CONSUMO ADICIONAL
    # =================================================

    def test_D6_119_modelo_repeticion(self):

        (
            pedido,
            reserva,
            preparacion,
            cocinero,
            incidencia,
            repeticion
        ) = self.preparar_repeticion_modelo_prueba()

        repeticion.refresh_from_db()
        incidencia.refresh_from_db()
        pedido.refresh_from_db()
        reserva.refresh_from_db()
        preparacion.refresh_from_db()

        self.assertEqual(
            repeticion.incidencia_origen_id,
            incidencia.pk
        )

        self.assertEqual(
            repeticion.preparacion_id,
            preparacion.pk
        )

        self.assertEqual(
            repeticion.administrador.pk,
            self.administrador.pk
        )

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        self.assertIsNotNone(
            repeticion.fecha_autorizacion
        )

        self.assertIsNone(
            repeticion.responsable_id
        )

        self.assertIsNone(
            repeticion.fecha_inicio
        )

        self.assertIsNone(
            repeticion.fecha_fin
        )

        self.assertIsNone(
            repeticion.fecha_cancelacion
        )

        self.assertIsNone(
            incidencia.repeticion_afectada_id
        )

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.REPETIR,
            'Producto original descartado.'
        )

        self.assertEqual(
            incidencia.repeticion_autorizada.pk,
            repeticion.pk
        )

        # La venta original conserva una sola unidad.

        self.assertEqual(
            pedido.detalles.get().cantidad,
            1
        )

        self.assertEqual(
            Preparacion.objects.filter(
                detalle__pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            pedido.total,
            Decimal('50.00')
        )

        self.assertEqual(
            VentaCaja.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        # La reserva original permanece cerrada.

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertEqual(
            reserva.detalles.get().cantidad_consumida,
            Decimal('80.000')
        )

        # Solo existe el consumo original.

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=preparacion
            ).count(),
            1
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            2
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print(
            '\nD6-119: OK. Repeticion registrada sin consumo adicional.'
        )

    # =================================================
    # D6-120: UNA REPETICION POR INCIDENCIA
    # =================================================

    def test_D6_120_repeticion_duplicada(self):

        (
            pedido,
            reserva,
            preparacion,
            cocinero,
            incidencia,
            repeticion
        ) = self.preparar_repeticion_modelo_prueba()

        estado_antes = self.obtener_estado_repeticiones()

        with self.assertRaises(IntegrityError):

            with transaction.atomic():

                RepeticionPreparacion.objects.create(
                    incidencia_origen=incidencia
                )

        # Comprobar que solamente existe una repeticion
        # registrada para la incidencia original.

        self.assertEqual(
            RepeticionPreparacion.objects.filter(
                incidencia_origen=incidencia
            ).count(),
            1
        )

        # Limpiar la cache de relaciones de Django
        # despues del intento fallido de creacion.

        incidencia.refresh_from_db()

        repeticion.refresh_from_db()

        # Comprobar directamente el registro persistido.

        repeticion_persistida = (
            RepeticionPreparacion.objects.get(
                incidencia_origen_id=incidencia.pk
            )
        )

        self.assertEqual(
            repeticion_persistida.pk,
            repeticion.pk
        )

        # Verificar tambien la relacion inversa.

        self.assertEqual(
            incidencia.repeticion_autorizada.pk,
            repeticion.pk
        )

        # Confirmar que el intento fallido no produjo
        # modificaciones en los registros existentes.

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print(
            '\nD6-120: OK. Incidencia protegida contra repeticiones duplicadas.'
        )

    # =================================================
    # D6-121: ESTADOS, RESPONSABLE Y FECHAS
    # =================================================

    def test_D6_121_restricciones_repeticion(self):

        (
            pedido,
            reserva,
            preparacion,
            cocinero,
            incidencia,
            repeticion
        ) = self.preparar_repeticion_modelo_prueba()

        ahora = timezone.now()

        estado_antes = self.obtener_estado_repeticiones()

        casos_invalidos = [

            # Estado desconocido.

            {
                'estado': 'estado_inexistente'
            },

            # Una repeticion autorizada no debe
            # tener responsable ni inicio todavia.

            {
                'responsable_id': cocinero.pk
            },
            {
                'fecha_inicio': ahora
            },

            # No iniciar sin responsable ni fecha.

            {
                'estado': RepeticionPreparacion.Estado.PREPARACION
            },

            # No finalizar sin haber iniciado.

            {
                'estado': RepeticionPreparacion.Estado.LISTA,
                'fecha_fin': ahora
            },

            # No cancelar sin fecha de cancelacion.

            {
                'estado': RepeticionPreparacion.Estado.CANCELADA
            },

            # No iniciar antes de la autorizacion.

            {
                'estado': RepeticionPreparacion.Estado.PREPARACION,
                'responsable_id': cocinero.pk,
                'fecha_inicio': (
                    repeticion.fecha_autorizacion
                    - timedelta(seconds=1)
                )
            },

            # No finalizar antes de iniciar.

            {
                'estado': RepeticionPreparacion.Estado.LISTA,
                'responsable_id': cocinero.pk,
                'fecha_inicio': ahora,
                'fecha_fin': ahora - timedelta(seconds=1)
            },

            # No cancelar antes de autorizar.

            {
                'estado': RepeticionPreparacion.Estado.CANCELADA,
                'fecha_cancelacion': (
                    repeticion.fecha_autorizacion
                    - timedelta(seconds=1)
                )
            }

        ]

        for datos in casos_invalidos:

            with self.subTest(datos=datos):

                with self.assertRaises(IntegrityError):

                    with transaction.atomic():

                        RepeticionPreparacion.objects.filter(
                            pk=repeticion.pk
                        ).update(**datos)

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        # =============================================
        # SIMULAR ESTADOS VALIDOS DEL MODELO
        # =============================================

        estado_fisico_antes = (
            self.obtener_estado_reasignaciones()
        )

        inicio = timezone.now()

        RepeticionPreparacion.objects.filter(
            pk=repeticion.pk
        ).update(
            estado=RepeticionPreparacion.Estado.PREPARACION,
            responsable_id=cocinero.pk,
            fecha_inicio=inicio
        )

        repeticion.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.PREPARACION
        )

        self.assertEqual(
            repeticion.responsable_id,
            cocinero.pk
        )

        self.assertIsNotNone(
            repeticion.fecha_inicio
        )

        self.assertIsNone(
            repeticion.fecha_fin
        )

        # Simular una finalizacion valida.

        fin = timezone.now()

        RepeticionPreparacion.objects.filter(
            pk=repeticion.pk
        ).update(
            estado=RepeticionPreparacion.Estado.LISTA,
            fecha_fin=fin
        )

        repeticion.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.LISTA
        )

        self.assertGreaterEqual(
            repeticion.fecha_fin,
            repeticion.fecha_inicio
        )

        # Una cancelacion posterior debe conservar
        # las fechas anteriores.

        estado_antes = self.obtener_estado_repeticiones()

        with self.assertRaises(IntegrityError):

            with transaction.atomic():

                RepeticionPreparacion.objects.filter(
                    pk=repeticion.pk
                ).update(
                    estado=RepeticionPreparacion.Estado.CANCELADA,
                    fecha_cancelacion=(
                        repeticion.fecha_fin
                        - timedelta(seconds=1)
                    )
                )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        RepeticionPreparacion.objects.filter(
            pk=repeticion.pk
        ).update(
            estado=RepeticionPreparacion.Estado.CANCELADA,
            fecha_cancelacion=timezone.now()
        )

        repeticion.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.CANCELADA
        )

        self.assertEqual(
            repeticion.fecha_inicio,
            inicio
        )

        self.assertEqual(
            repeticion.fecha_fin,
            fin
        )

        self.assertGreaterEqual(
            repeticion.fecha_cancelacion,
            repeticion.fecha_fin
        )

        # Las modificaciones anteriores simulan
        # estados del modelo, no consumos reales.

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_fisico_antes
        )

        print(
            '\nD6-121: OK. Estados, responsables y fechas protegidos.'
        )

    # =================================================
    # D6-122: INCIDENCIAS EN INTENTOS ADICIONALES
    # =================================================

    def test_D6_122_trazabilidad_repeticiones(self):

        (
            pedido,
            reserva,
            preparacion,
            cocinero,
            incidencia,
            repeticion
        ) = self.preparar_repeticion_modelo_prueba()

        estado_fisico_antes = (
            self.obtener_estado_reasignaciones()
        )

        # Simular el inicio de una repeticion.
        # Exclusivamente para probar las relaciones.

        RepeticionPreparacion.objects.filter(
            pk=repeticion.pk
        ).update(
            estado=RepeticionPreparacion.Estado.PREPARACION,
            responsable_id=cocinero.pk,
            fecha_inicio=timezone.now()
        )

        repeticion.refresh_from_db()

        # Una segunda incidencia identifica
        # el intento adicional que resulto afectado.

        segunda_incidencia = IncidenciaPreparacion.objects.create(
            preparacion=preparacion,
            repeticion_afectada=repeticion,
            reportante=cocinero,
            clave_operacion=uuid4(),
            tipo=IncidenciaPreparacion.Tipo.PREPARACION_INCORRECTA,
            descripcion='El segundo intento presenta un problema.'
        )

        self.assertEqual(
            segunda_incidencia.preparacion_id,
            preparacion.pk
        )

        self.assertEqual(
            segunda_incidencia.repeticion_afectada_id,
            repeticion.pk
        )

        self.assertEqual(
            segunda_incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        self.assertIsNone(
            incidencia.repeticion_afectada_id
        )

        self.assertEqual(
            repeticion.incidencias_detectadas.get().pk,
            segunda_incidencia.pk
        )

        self.assertEqual(
            preparacion.incidencias.count(),
            2
        )

        self.assertEqual(
            RepeticionPreparacion.objects.count(),
            1
        )

        estado_antes = self.obtener_estado_repeticiones()

        # No eliminar la incidencia que origino
        # una repeticion.

        with self.assertRaises(ProtectedError) as error:

            incidencia.delete()

        self.assertIn(
            repeticion,
            error.exception.protected_objects
        )

        # No eliminar la repeticion referenciada
        # por una nueva incidencia.

        with self.assertRaises(ProtectedError) as error:

            repeticion.delete()

        self.assertIn(
            segunda_incidencia,
            error.exception.protected_objects
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_fisico_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print(
            '\nD6-122: OK. Trazabilidad entre incidencias e intentos protegida.'
        )


    # =================================================
    # D.6.4.4.3.2: AUTORIZACION Y CONSUMO ADICIONAL
    # =================================================

    def autorizar_repeticion_prueba(self, incidencia):

        return autorizar_repeticion(
            incidencia_id=incidencia.pk,
            administrador=self.administrador,
            motivo_resolucion='Se autoriza repetir el producto.',
            destino_producto='Producto afectado descartado.'
        )

    def preparar_repeticion_real(self, finalizar_original=False):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        if finalizar_original:

            self.verificar_accion_cocina_ok(
                preparacion,
                'finalizar',
                cocinero
            )

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero
        )

        self.assertTrue(creada)

        repeticion, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        pedido.refresh_from_db()
        reserva.refresh_from_db()
        preparacion.refresh_from_db()
        incidencia.refresh_from_db()

        return (
            pedido,
            reserva,
            preparacion,
            cocinero,
            incidencia,
            repeticion
        )

    def abastecer_lote_repeticion_prueba(self, cantidad=100):

        lote, movimiento = registrar_movimiento(
            usuario=self.administrador,
            lote_id=self.lote.pk,
            tipo=MovimientoInventario.Tipo.ENTRADA,
            cantidad=Decimal(str(cantidad)),
            unidad=self.ingrediente.unidad,
            motivo='Abastecimiento para prueba de repetición.'
        )

        self.lote.refresh_from_db()

        return lote, movimiento

    def obtener_reserva_original_repeticion(self, reserva):

        return {
            'reserva': ReservaInventario.objects.filter(
                pk=reserva.pk
            ).values().get(),

            'asignaciones': list(
                DetalleReservaInventario.objects.filter(
                    reserva_id=reserva.pk
                ).order_by('pk').values()
            )
        }

    # =================================================
    # D6-123: RESTRICCIONES DE MOVIMIENTOS
    # =================================================

    def test_D6_123_movimientos_repeticion_restricciones(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        lote = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REP-RESTRICCIONES',
            cantidad=100,
            dias_caducidad=60
        )

        estado_antes = self.obtener_estado_repeticiones()

        casos_invalidos = [
            {
                'tipo': 'consumo',
                'preparacion': preparacion,
                'repeticion': repeticion
            },
            {
                'tipo': 'consumo',
                'preparacion': None,
                'repeticion': None
            },
            {
                'tipo': 'merma',
                'preparacion': None,
                'repeticion': repeticion
            }
        ]

        for datos in casos_invalidos:

            with self.subTest(datos=datos):

                with self.assertRaises(IntegrityError):

                    with transaction.atomic():

                        MovimientoInventario.objects.create(
                            lote=lote,
                            usuario=cocinero,
                            cantidad=Decimal('-1.000'),
                            existencia_anterior=Decimal('100.000'),
                            existencia_posterior=Decimal('99.000'),
                            motivo='Movimiento inválido de prueba.',
                            **datos
                        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.assertFalse(
            MovimientoInventario.objects.filter(
                repeticion=repeticion
            ).exists()
        )

        print('\nD6-123: OK. Restricciones por intento protegidas.')

    # =================================================
    # D6-124: AUTORIZACION Y BLOQUEOS
    # =================================================
    # =================================================
    # D6-124: AUTORIZACION Y BLOQUEOS
    # =================================================

    def test_D6_124_autorizacion_repeticion(self):

        self.maxDiff = None

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        self.verificar_accion_cocina_ok(
            preparacion,
            'finalizar',
            cocinero
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero
        )

        self.assertTrue(creada)

        # =============================================
        # CAPTURAR ESTADO ANTES DE AUTORIZAR
        # =============================================

        estado_antes = self.obtener_estado_reasignaciones()

        pedido_antes = Pedido.objects.filter(
            pk=pedido.pk
        ).values().get()

        # =============================================
        # AUTORIZAR REPETICION
        # =============================================

        repeticion, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.REPETIR,
            'Producto afectado descartado.'
        )

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        # =============================================
        # VERIFICAR ESTADO OPERATIVO DEL PEDIDO
        # =============================================

        pedido.refresh_from_db()

        pedido_despues = Pedido.objects.filter(
            pk=pedido.pk
        ).values().get()

        self.assertEqual(
            pedido_despues['estado'],
            Pedido.Estado.PREPARACION.value
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        # Verificar que la fecha de actualizacion
        # no sea anterior a la registrada previamente.

        self.assertGreaterEqual(
            pedido_despues['update'],
            pedido_antes['update']
        )

        # =============================================
        # VERIFICAR QUE LOS DEMAS CAMPOS NO CAMBIARON
        # =============================================

        self.assertEqual(
            set(pedido_antes.keys()),
            set(pedido_despues.keys())
        )

        for campo, valor_original in pedido_antes.items():

            if campo in ('estado', 'update'):

                continue

            with self.subTest(campo=campo):

                self.assertEqual(
                    pedido_despues[campo],
                    valor_original,
                    f'El campo {campo} fue modificado inesperadamente.'
                )

        # =============================================
        # ACTUALIZAR SNAPSHOT ESPERADO
        # =============================================

        pedido_esperado = dict(pedido_antes)

        pedido_esperado['estado'] = (
            Pedido.Estado.PREPARACION.value
        )

        pedido_esperado['update'] = (
            pedido_despues['update']
        )

        self.assertEqual(
            pedido_despues,
            pedido_esperado
        )

        for registros in estado_antes.values():

            if isinstance(registros, list):

                for indice, registro in enumerate(registros):

                    if registro == pedido_antes:

                        registros[indice] = pedido_esperado

        self.assertEqual(
            self.obtener_estado_reasignaciones(),
            estado_antes
        )

        # =============================================
        # VERIFICAR IDEMPOTENCIA DE LA AUTORIZACION
        # =============================================

        estado_antes = self.obtener_estado_repeticiones()

        repetida, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            repeticion.pk
        )

        with self.assertRaises(ErrorIncidencia):

            autorizar_repeticion(
                incidencia.pk,
                self.administrador,
                'Motivo diferente.',
                'Producto afectado descartado.'
            )

        # =============================================
        # VERIFICAR BLOQUEO DE LA PREPARACION ORIGINAL
        # =============================================

        respuesta = self.ejecutar_accion_cocina(
            preparacion.pk,
            'finalizar',
            cocinero
        )

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertEqual(
            respuesta.json()['code'],
            'repeticion_autorizada'
        )

        # =============================================
        # VERIFICAR BLOQUEO DE ENTREGA
        # =============================================

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        # =============================================
        # BLOQUEAR INCIDENCIAS SOBRE EL INTENTO ORIGINAL
        # =============================================

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_prueba(
                preparacion,
                cocinero
            )

        self.assertFalse(
            Entrega.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print(
            '\nD6-124: OK. Autorizacion idempotente y bloqueos correctos.'
        )

    # =================================================
    # D6-125: CONSUMO ADICIONAL EN EL MISMO LOTE
    # =================================================

    def test_D6_125_consumo_repeticion_mismo_lote(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        self.abastecer_lote_repeticion_prueba(100)

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        movimiento_original = (
            MovimientoInventario.objects.filter(
                preparacion=preparacion
            ).values().get()
        )

        venta_original = VentaCaja.objects.filter(
            pedido=pedido
        ).values().get()

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.PREPARACION
        )

        self.assertEqual(
            repeticion.responsable_id,
            cocinero.pk
        )

        self.assertIsNotNone(repeticion.fecha_inicio)

        self.assertIsNone(repeticion.fecha_fin)

        movimiento = MovimientoInventario.objects.get(
            repeticion=repeticion
        )

        self.assertIsNone(movimiento.preparacion_id)

        self.assertEqual(
            movimiento.lote_id,
            self.lote.pk
        )

        self.assertEqual(
            movimiento.cantidad,
            Decimal('-80.000')
        )

        self.assertEqual(
            movimiento.existencia_anterior,
            Decimal('120.000')
        )

        self.assertEqual(
            movimiento.existencia_posterior,
            Decimal('40.000')
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                preparacion=preparacion
            ).values().get(),
            movimiento_original
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.assertEqual(
            VentaCaja.objects.filter(
                pedido=pedido
            ).values().get(),
            venta_original
        )

        datos = MovimientoInventarioSerializer(movimiento).data

        self.assertIsNone(datos['preparacion'])

        self.assertEqual(
            datos['repeticion'],
            repeticion.pk
        )

        estado_antes = self.obtener_estado_repeticiones()

        # Un segundo inicio no consume nuevamente.

        repetida, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertFalse(iniciada)

        self.assertEqual(
            repetida.pk,
            repeticion.pk
        )

        # MySQL debe proteger tambien contra un
        # movimiento duplicado creado directamente.

        with self.assertRaises(IntegrityError):

            with transaction.atomic():

                MovimientoInventario.objects.create(
                    lote=self.lote,
                    usuario=cocinero,
                    repeticion=repeticion,
                    tipo=MovimientoInventario.Tipo.CONSUMO,
                    cantidad=Decimal('-1.000'),
                    existencia_anterior=Decimal('40.000'),
                    existencia_posterior=Decimal('39.000'),
                    motivo='Consumo duplicado de prueba.'
                )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-125: OK. Consumo adicional independiente e idempotente.')

    # =================================================
    # D6-126: FEFO Y RECETA HISTORICA
    # =================================================

    def test_D6_126_repeticion_fefo_snapshot(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        self.vencer_lote_prueba(self.lote)

        temprano = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REP-FEFO-01',
            cantidad=20,
            dias_caducidad=10
        )

        posterior = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REP-FEFO-02',
            cantidad=100,
            dias_caducidad=60
        )

        # Cambiar la receta actual del producto.
        # La repeticion debe conservar los 80 g
        # establecidos en el snapshot de la venta.

        actualizadas = RecetaProducto.objects.filter(
            producto=self.producto,
            ingrediente=self.ingrediente
        ).update(
            cantidad=Decimal('5.000')
        )

        self.assertEqual(actualizadas, 1)

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        consumos = {
            movimiento.lote_id: -movimiento.cantidad
            for movimiento in MovimientoInventario.objects.filter(
                repeticion=repeticion
            )
        }

        self.assertEqual(
            consumos,
            {
                temprano.pk: Decimal('20.000'),
                posterior.pk: Decimal('60.000')
            }
        )

        temprano.refresh_from_db()
        posterior.refresh_from_db()
        self.lote.refresh_from_db()

        self.assertEqual(
            temprano.existencia,
            self.CERO
        )

        self.assertEqual(
            posterior.existencia,
            Decimal('40.000')
        )

        self.assertEqual(
            self.lote.existencia,
            Decimal('20.000')
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=60,
            reservada=0,
            disponible=40
        )

        print('\nD6-126: OK. FEFO y receta historica conservados.')

    # =================================================
    # D6-127: NO CONSUMIR INVENTARIO COMPROMETIDO
    # =================================================

    def test_D6_127_repeticion_stock_comprometido(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        self.abastecer_lote_repeticion_prueba(100)

        otro_pedido = self.crear_pedido()

        otra_reserva, creada = reservar_inventario_pedido(
            otro_pedido.pk
        )

        self.assertTrue(creada)

        self.verificar_inventario(
            fisica=120,
            reservada=80,
            disponible=40
        )

        estado_antes = self.obtener_estado_repeticiones()

        with self.assertRaisesRegex(
            ErrorRepeticion,
            'Inventario disponible insuficiente'
        ):

            iniciar_repeticion(
                repeticion.pk,
                cocinero
            )

        repeticion.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        self.assertIsNone(repeticion.fecha_inicio)

        self.assertFalse(
            MovimientoInventario.objects.filter(
                repeticion=repeticion
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=120,
            reservada=80,
            disponible=40
        )

        print('\nD6-127: OK. Inventario reservado protegido contra repeticiones.')

    # =================================================
    # D6-128: PERMISOS Y VALIDACIONES
    # =================================================

    def test_D6_128_repeticion_permisos(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_repeticiones()

        for usuario in (
            cocinero,
            pedido.cajero,
            None
        ):

            with self.assertRaises(ErrorIncidencia):

                autorizar_repeticion(
                    incidencia.pk,
                    usuario,
                    'Autorización inválida.',
                    'Producto descartado.'
                )

        for destino in (
            '',
            '   ',
            'x'*256,
            None
        ):

            with self.assertRaises(ErrorIncidencia):

                autorizar_repeticion(
                    incidencia.pk,
                    self.administrador,
                    'Motivo válido.',
                    destino
                )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        repeticion, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        User = get_user_model()

        otro_cocinero = User.objects.create_user(
            username='cocinero_ajeno_repeticion',
            password='ClavePrueba2026!'
        )

        otro_cocinero.groups.add(
            cocinero.groups.get(name='cocinero')
        )

        self.abastecer_lote_repeticion_prueba(100)

        estado_antes = self.obtener_estado_repeticiones()

        for usuario in (
            self.administrador,
            pedido.cajero,
            otro_cocinero,
            None
        ):

            with self.assertRaises(ErrorRepeticion):

                iniciar_repeticion(
                    repeticion.pk,
                    usuario
                )

        for identificador in (
            None,
            False,
            0,
            -1,
            999999999
        ):

            with self.assertRaises(ErrorRepeticion):

                iniciar_repeticion(
                    identificador,
                    cocinero
                )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=120,
            reservada=0,
            disponible=120
        )

        print('\nD6-128: OK. Permisos administrativos y de cocina protegidos.')


    # =================================================
    # D6-129: ROLLBACK DE CONSUMO ADICIONAL
    # =================================================

    def test_D6_129_repeticion_rollback(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REP-ROLLBACK',
            cantidad=100,
            dias_caducidad=60
        )

        estado_antes = self.obtener_estado_repeticiones()

        guardar_original = MovimientoInventario.save

        def guardar_y_fallar(instancia, *args, **kwargs):

            guardar_original(
                instancia,
                *args,
                **kwargs
            )

            if instancia.repeticion_id == repeticion.pk:

                self.assertTrue(
                    MovimientoInventario.objects.filter(
                        pk=instancia.pk
                    ).exists()
                )

                raise RuntimeError(
                    'Fallo simulado en consumo adicional'
                )

        with patch.object(
            MovimientoInventario,
            'save',
            new=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado en consumo adicional'
            ):

                iniciar_repeticion(
                    repeticion.pk,
                    cocinero
                )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        repeticion.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        self.assertIsNone(repeticion.responsable_id)

        self.assertIsNone(repeticion.fecha_inicio)

        self.assertFalse(
            MovimientoInventario.objects.filter(
                repeticion=repeticion
            ).exists()
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=120,
            reservada=0,
            disponible=120
        )

        # Reintentar despues de retirar el fallo.

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        self.assertEqual(
            MovimientoInventario.objects.filter(
                repeticion=repeticion
            ).count(),
            2
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-129: OK. Rollback de consumo adicional y reintento correcto.')


    # =================================================
    # D6-130: INICIO CONCURRENTE DE REPETICION
    # =================================================

    def test_D6_130_inicio_repeticion_concurrente(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        self.abastecer_lote_repeticion_prueba(100)

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        def iniciar():

            User = get_user_model()

            usuario = User.objects.get(
                pk=cocinero.pk
            )

            resultado, iniciada = iniciar_repeticion(
                repeticion.pk,
                usuario
            )

            return resultado.pk, iniciada

        primero, segundo = self.ejecutar_simultaneamente(
            iniciar,
            iniciar
        )

        self.assertEqual(
            primero[0],
            repeticion.pk
        )

        self.assertEqual(
            segundo[0],
            repeticion.pk
        )

        self.assertCountEqual(
            [primero[1], segundo[1]],
            [True, False]
        )

        repeticion.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.PREPARACION
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                repeticion=repeticion
            ).count(),
            1
        )

        movimiento = MovimientoInventario.objects.get(
            repeticion=repeticion
        )

        self.assertEqual(
            movimiento.cantidad,
            Decimal('-80.000')
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-130: OK. Inicio simultaneo sin consumo duplicado.')

        print('Resultados:', primero, segundo)


    # =================================================
    # D6-131: REPETICION VS NUEVA RESERVA
    # =================================================

    def test_D6_131_repeticion_vs_reserva(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        self.vencer_lote_prueba(self.lote)

        lote_vigente = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='REP-CONCURRENCIA',
            cantidad=100,
            dias_caducidad=60
        )

        otro_pedido = self.crear_pedido()

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        def iniciar():

            try:

                resultado, iniciada = iniciar_repeticion(
                    repeticion.pk,
                    cocinero
                )

                return 'aceptada', resultado.pk

            except ErrorRepeticion as error:

                return 'rechazada', str(error)

        def reservar():

            try:

                nueva, creada = reservar_inventario_pedido(
                    otro_pedido.pk
                )

                return 'aceptada', nueva.pk

            except ErrorReserva as error:

                return 'rechazada', str(error)

        resultado_repeticion, resultado_reserva = (
            self.ejecutar_simultaneamente(
                iniciar,
                reservar
            )
        )

        self.assertCountEqual(
            [
                resultado_repeticion[0],
                resultado_reserva[0]
            ],
            [
                'aceptada',
                'rechazada'
            ]
        )

        repeticion.refresh_from_db()
        lote_vigente.refresh_from_db()

        if resultado_repeticion[0] == 'aceptada':

            self.assertEqual(
                repeticion.estado,
                RepeticionPreparacion.Estado.PREPARACION
            )

            self.assertEqual(
                lote_vigente.existencia,
                Decimal('20.000')
            )

            self.assertFalse(
                ReservaInventario.objects.filter(
                    pedido=otro_pedido
                ).exists()
            )

            movimiento = MovimientoInventario.objects.get(
                repeticion=repeticion
            )

            self.assertEqual(
                movimiento.lote_id,
                lote_vigente.pk
            )

            self.assertEqual(
                movimiento.cantidad,
                Decimal('-80.000')
            )

            self.verificar_disponibilidad_reasignacion(
                fisica=40,
                reservada=0,
                disponible=20
            )

        else:

            self.assertEqual(
                repeticion.estado,
                RepeticionPreparacion.Estado.AUTORIZADA
            )

            self.assertEqual(
                lote_vigente.existencia,
                Decimal('100.000')
            )

            nueva_reserva = ReservaInventario.objects.get(
                pedido=otro_pedido
            )

            self.assertEqual(
                nueva_reserva.detalles.get(
                    lote=lote_vigente
                ).cantidad_pendiente,
                Decimal('80.000')
            )

            self.assertFalse(
                MovimientoInventario.objects.filter(
                    repeticion=repeticion
                ).exists()
            )

            self.verificar_disponibilidad_reasignacion(
                fisica=120,
                reservada=80,
                disponible=20
            )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        print('\nD6-131: OK. Repeticion y nueva reserva sin comprometer inventario.')

        print('Repeticion:', resultado_repeticion)
        print('Nueva reserva:', resultado_reserva)


    # =================================================
    # D6-132: PROTECCION DE CANCELACIONES
    # =================================================
    # =================================================
    # D6-132: COMPATIBILIDAD DE CANCELACIONES
    # =================================================

    def test_D6_132_cancelaciones_con_repeticion(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            primera,
            cocinero
        )

        self.assertTrue(creada)

        repeticion, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        # Una cancelacion total sin declarar el
        # destino de la unidad iniciada debe rechazarse.

        solicitud, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'Cancelar pedido con repetición.'
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_repeticiones()

        with self.assertRaises(ErrorCancelacion):

            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos={}
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        solicitud, modificada = resolver_cancelacion_total(
            solicitud.pk,
            self.administrador,
            False,
            'Se conserva la unidad en repetición.'
        )

        self.assertTrue(modificada)

        # Una cancelacion parcial de la unidad
        # iniciada tambien requiere su destino.

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [primera]
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_repeticiones()

        with self.assertRaises(ErrorCancelacion):

            self.aprobar_parcial_prueba(
                solicitud,
                destinos={}
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        solicitud, modificada = resolver_cancelacion_parcial(
            solicitud.pk,
            self.administrador,
            False,
            'No se cancela la unidad repetida.'
        )

        self.assertTrue(modificada)

        # Cancelar otra unidad sin repeticion.

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [segunda]
        )

        self.assertTrue(creada)

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud
        )

        self.assertTrue(modificada)

        primera.refresh_from_db()
        segunda.refresh_from_db()
        repeticion.refresh_from_db()
        reserva.refresh_from_db()

        self.assertFalse(primera.cancelada)

        self.assertTrue(segunda.cancelada)

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertFalse(
            MovimientoInventario.objects.filter(
                repeticion=repeticion
            ).exists()
        )

        self.verificar_inventario(
            fisica=70,
            reservada=0,
            disponible=70
        )

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        movimiento = MovimientoInventario.objects.get(
            repeticion=repeticion
        )

        self.assertEqual(
            movimiento.cantidad,
            Decimal('-30.000')
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print(
            '\nD6-132: OK. Cancelaciones y repeticiones compatibles.'
        )

    # =================================================
    # D.6.4.4.3.3.1: FINALIZACION Y ENTREGA
    # =================================================

    def preparar_repeticion_iniciada_prueba(
        self,
        finalizar_original=False
    ):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real(
            finalizar_original=finalizar_original
        )

        self.abastecer_lote_repeticion_prueba(100)

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        pedido.refresh_from_db()
        reserva.refresh_from_db()
        preparacion.refresh_from_db()

        return (
            pedido,
            reserva,
            preparacion,
            cocinero,
            incidencia,
            repeticion
        )

    def obtener_estado_historico_repeticion(
        self,
        pedido,
        reserva
    ):

        return {
            'reserva_original': (
                self.obtener_reserva_original_repeticion(
                    reserva
                )
            ),

            'preparaciones': list(
                Preparacion.objects.filter(
                    detalle__pedido_id=pedido.pk
                ).order_by('pk').values()
            ),

            'detalles': list(
                DetallePedido.objects.filter(
                    pedido_id=pedido.pk
                ).order_by('pk').values()
            ),

            'ventas': list(
                VentaCaja.objects.filter(
                    pedido_id=pedido.pk
                ).order_by('pk').values()
            ),

            'turnos': list(
                TurnoCaja.objects.order_by('pk').values()
            ),

            'lotes': list(
                LoteInventario.objects.order_by('pk').values()
            ),

            'movimientos': list(
                MovimientoInventario.objects.order_by('pk').values()
            ),

            'incidencias': list(
                IncidenciaPreparacion.objects.filter(
                    preparacion__detalle__pedido_id=pedido.pk
                ).order_by('pk').values()
            )
        }
    
    # =================================================
    # D6-133: REABRIR OPERATIVAMENTE UN PEDIDO LISTO
    # =================================================

    def test_D6_133_estado_operativo_repeticion(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real(
            finalizar_original=True
        )

        self.assertEqual(
            preparacion.estado,
            Preparacion.Estado.LISTO
        )

        self.assertIsNotNone(
            preparacion.fecha_fin
        )

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        self.assertEqual(
            obtener_estado_operativo_preparacion(
                preparacion
            ),
            Preparacion.Estado.PREPARACION
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        estado_antes = self.obtener_estado_repeticiones()

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertFalse(
            Entrega.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-133: OK. Pedido listo reabierto operativamente.')

    # =================================================
    # D6-134: FINALIZAR REPETICION
    # =================================================

    def test_D6_134_finalizar_repeticion(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        inicio_repeticion = repeticion.fecha_inicio

        estado_antes = (
            self.obtener_estado_historico_repeticion(
                pedido,
                reserva
            )
        )

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.LISTA
        )

        self.assertEqual(
            repeticion.fecha_inicio,
            inicio_repeticion
        )

        self.assertIsNotNone(
            repeticion.fecha_fin
        )

        self.assertGreaterEqual(
            repeticion.fecha_fin,
            repeticion.fecha_inicio
        )

        pedido.refresh_from_db()
        preparacion.refresh_from_db()
        reserva.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        # Conservar el estado historico del intento
        # original que no llego a finalizarse.

        self.assertEqual(
            preparacion.estado,
            Preparacion.Estado.PREPARACION
        )

        self.assertIsNone(
            preparacion.fecha_fin
        )

        self.assertEqual(
            obtener_estado_operativo_preparacion(
                preparacion
            ),
            Preparacion.Estado.LISTO
        )

        self.assertEqual(
            self.obtener_estado_historico_repeticion(
                pedido,
                reserva
            ),
            estado_antes
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        self.assertEqual(
            pedido.total,
            Decimal('50.00')
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-134: OK. Repeticion finalizada sin alterar historial.')

    # =================================================
    # D6-135: IDEMPOTENCIA Y ENTREGA
    # =================================================

    def test_D6_135_entrega_repeticion_idempotente(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        estado_antes = self.obtener_estado_repeticiones()

        repetida, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            repeticion.pk
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        historico_antes = (
            self.obtener_estado_historico_repeticion(
                pedido,
                reserva
            )
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            Entrega.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            Preparacion.objects.filter(
                detalle__pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            RepeticionPreparacion.objects.filter(
                incidencia_origen__preparacion=preparacion
            ).count(),
            1
        )

        self.assertEqual(
            VentaCaja.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            self.obtener_estado_historico_repeticion(
                pedido,
                reserva
            ),
            historico_antes
        )

        # Una finalizacion repetida incluso despues
        # de entregar no debe cambiar el pedido.

        estado_antes = self.obtener_estado_repeticiones()

        repetida, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            repeticion.pk
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertIn(
            respuesta.status_code,
            (400, 409),
            respuesta.content.decode()
        )

        self.assertEqual(
            Entrega.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-135: OK. Finalizacion y entrega sin duplicar operaciones.')


    # =================================================
    # D6-136: ESTADO DE PEDIDOS CON VARIAS UNIDADES
    # =================================================

    def test_D6_136_estado_pedido_varias_unidades(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        self.verificar_accion_cocina_ok(
            primera,
            'finalizar',
            cocinero
        )

        incidencia, creada = self.reportar_incidencia_prueba(
            primera,
            cocinero
        )

        self.assertTrue(creada)

        repeticion, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        # La segunda unidad puede continuar.

        self.verificar_accion_cocina_ok(
            segunda,
            'iniciar',
            cocinero
        )

        self.verificar_accion_cocina_ok(
            segunda,
            'finalizar',
            cocinero
        )

        pedido.refresh_from_db()
        primera.refresh_from_db()
        segunda.refresh_from_db()

        # Las dos preparaciones originales estan
        # listas, pero la primera requiere repeticion.

        self.assertEqual(
            primera.estado,
            Preparacion.Estado.LISTO
        )

        self.assertEqual(
            segunda.estado,
            Preparacion.Estado.LISTO
        )

        self.assertEqual(
            obtener_estado_operativo_preparacion(primera),
            Preparacion.Estado.PREPARACION
        )

        self.assertEqual(
            obtener_estado_operativo_preparacion(segunda),
            Preparacion.Estado.LISTO
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            409
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            obtener_estado_operativo_preparacion(primera),
            Preparacion.Estado.LISTO
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            pedido.total,
            Decimal('100.00')
        )

        self.assertEqual(
            Preparacion.objects.filter(
                detalle__pedido=pedido
            ).count(),
            2
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                repeticion=repeticion
            ).count(),
            1
        )

        self.verificar_inventario(
            fisica=10,
            reservada=0,
            disponible=10
        )

        print('\nD6-136: OK. Estado general calculado mediante intentos activos.')


    # =================================================
    # D6-137: CONSUMO INCONSISTENTE AL FINALIZAR
    # =================================================

    def test_D6_137_finalizar_consumo_inconsistente(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        movimiento = MovimientoInventario.objects.get(
            repeticion=repeticion
        )

        # Simular corrupcion del registro exclusivamente
        # dentro de la base temporal de pruebas.

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=Decimal('-79.000'),
            existencia_posterior=Decimal('41.000')
        )

        estado_antes = self.obtener_estado_repeticiones()

        with self.assertRaisesRegex(
            ErrorRepeticion,
            'no coincide con la receta histórica'
        ):

            finalizar_repeticion(
                repeticion.pk,
                cocinero
            )

        repeticion.refresh_from_db()
        pedido.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.PREPARACION
        )

        self.assertIsNone(
            repeticion.fecha_fin
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        # Restaurar el movimiento original de prueba.

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=movimiento.cantidad,
            existencia_posterior=movimiento.existencia_posterior
        )

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-137: OK. Finalizacion con consumo inconsistente bloqueada.')

    # =================================================
    # D6-138: VALIDAR CONSUMOS ANTES DE ENTREGAR
    # =================================================

    def test_D6_138_entrega_consumo_repeticion_inconsistente(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        movimiento = MovimientoInventario.objects.get(
            repeticion=repeticion
        )

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=Decimal('-79.000'),
            existencia_posterior=Decimal('41.000')
        )

        estado_antes = self.obtener_estado_repeticiones()

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertIn(
            'consumo',
            str(respuesta.json()).casefold()
        )

        self.assertFalse(
            Entrega.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        # Restaurar el registro de consumo.

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=movimiento.cantidad,
            existencia_posterior=movimiento.existencia_posterior
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-138: OK. Entrega con consumo inconsistente rechazada.')

    # =================================================
    # D6-139: PERMISOS Y ESTADOS DE FINALIZACION
    # =================================================

    def test_D6_139_finalizar_repeticion_permisos(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        estado_antes = self.obtener_estado_repeticiones()

        # Una repeticion autorizada que todavia no
        # ha iniciado no puede finalizarse.

        with self.assertRaises(ErrorRepeticion):

            finalizar_repeticion(
                repeticion.pk,
                cocinero
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.abastecer_lote_repeticion_prueba(100)

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        User = get_user_model()

        otro_cocinero = User.objects.create_user(
            username='cocinero_finalizacion_ajena',
            password='ClavePrueba2026!'
        )

        otro_cocinero.groups.add(
            cocinero.groups.get(name='cocinero')
        )

        estado_antes = self.obtener_estado_repeticiones()

        for usuario in (
            self.administrador,
            pedido.cajero,
            otro_cocinero,
            None
        ):

            with self.assertRaises(ErrorRepeticion):

                finalizar_repeticion(
                    repeticion.pk,
                    usuario
                )

        for identificador in (
            None,
            False,
            0,
            -1,
            999999999
        ):

            with self.assertRaises(ErrorRepeticion):

                finalizar_repeticion(
                    identificador,
                    cocinero
                )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-139: OK. Permisos y estados de finalizacion protegidos.')


    # =================================================
    # D6-140: FINALIZACION VS ENTREGA CONCURRENTE
    # =================================================

    def test_D6_140_finalizar_repeticion_vs_entrega(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        historico_antes = (
            self.obtener_estado_historico_repeticion(
                pedido,
                reserva
            )
        )

        def finalizar():

            User = get_user_model()

            usuario = User.objects.get(
                pk=cocinero.pk
            )

            resultado, modificada = finalizar_repeticion(
                repeticion.pk,
                usuario
            )

            return (
                resultado.pk,
                modificada
            )

        def entregar():

            respuesta = self.ejecutar_entrega_prueba(
                pedido
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_finalizacion, resultado_entrega = (
            self.ejecutar_simultaneamente(
                finalizar,
                entregar
            )
        )

        self.assertEqual(
            resultado_finalizacion[0],
            repeticion.pk
        )

        self.assertTrue(
            resultado_finalizacion[1]
        )

        self.assertIn(
            resultado_entrega[0],
            (201, 409),
            resultado_entrega[1]
        )

        repeticion.refresh_from_db()
        pedido.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.LISTA
        )

        if resultado_entrega[0] == 409:

            # La entrega intento ejecutarse antes
            # de finalizar la repeticion.

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.LISTO
            )

            self.assertFalse(
                Entrega.objects.filter(
                    pedido=pedido
                ).exists()
            )

            respuesta = self.ejecutar_entrega_prueba(
                pedido
            )

            self.assertEqual(
                respuesta.status_code,
                201,
                respuesta.content.decode()
            )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            Entrega.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            self.obtener_estado_historico_repeticion(
                pedido,
                reserva
            ),
            historico_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-140: OK. Finalizacion y entrega concurrentes sincronizadas.')

        print(
            'Finalizacion:',
            resultado_finalizacion,
            '| Entrega:',
            resultado_entrega[0]
        )        


    # =================================================
    # D6-141: ROLLBACK DE FINALIZACION
    # =================================================

    def test_D6_141_finalizar_repeticion_rollback(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        estado_antes = self.obtener_estado_repeticiones()

        guardar_original = Pedido.save

        def guardar_y_fallar(instancia, *args, **kwargs):

            guardar_original(
                instancia,
                *args,
                **kwargs
            )

            if (
                instancia.pk == pedido.pk
                and instancia.estado == Pedido.Estado.LISTO
            ):

                repeticion_actual = (
                    RepeticionPreparacion.objects.get(
                        pk=repeticion.pk
                    )
                )

                self.assertEqual(
                    repeticion_actual.estado,
                    RepeticionPreparacion.Estado.LISTA
                )

                raise RuntimeError(
                    'Fallo simulado al finalizar repeticion'
                )

        with patch.object(
            Pedido,
            'save',
            new=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado al finalizar repeticion'
            ):

                finalizar_repeticion(
                    repeticion.pk,
                    cocinero
                )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        repeticion.refresh_from_db()
        pedido.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.PREPARACION
        )

        self.assertIsNone(
            repeticion.fecha_fin
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        # Reintentar despues de retirar el fallo.

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.LISTA
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-141: OK. Rollback de finalizacion y reintento correcto.')


    # =================================================
    # D.6.4.4.3.3.2: INCIDENCIAS SUCESIVAS
    # =================================================

    def reportar_incidencia_repeticion_prueba(
        self,
        repeticion,
        cocinero,
        clave=None,
        tipo='derrame',
        descripcion='El intento adicional se derramó.'
    ):

        return reportar_incidencia_repeticion(
            repeticion_id=repeticion.pk,
            usuario=cocinero,
            clave_operacion=clave if clave is not None else uuid4(),
            tipo=tipo,
            descripcion=descripcion
        )

    def preparar_repeticion_con_incidencia_prueba(
        self,
        finalizar=False,
        tipo='derrame'
    ):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        if finalizar:

            repeticion, modificada = finalizar_repeticion(
                repeticion.pk,
                cocinero
            )

            self.assertTrue(modificada)

        incidencia, creada = (
            self.reportar_incidencia_repeticion_prueba(
                repeticion,
                cocinero,
                tipo=tipo,
                descripcion='Incidencia detectada en el intento adicional.'
            )
        )

        self.assertTrue(creada)

        pedido.refresh_from_db()
        repeticion.refresh_from_db()

        return (
            pedido,
            reserva,
            preparacion,
            cocinero,
            incidencia_original,
            repeticion,
            incidencia
        )

    def obtener_consumos_historicos_prueba(self):

        return list(
            MovimientoInventario.objects.order_by(
                'pk'
            ).values()
        )


    # =================================================
    # D6-142: INCIDENCIA SOBRE REPETICION LISTA
    # =================================================

    def test_D6_142_incidencia_repeticion_lista(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        intento_antes = RepeticionPreparacion.objects.filter(
            pk=repeticion.pk
        ).values().get()

        incidencia, creada = (
            self.reportar_incidencia_repeticion_prueba(
                repeticion,
                cocinero
            )
        )

        self.assertTrue(creada)

        self.assertEqual(
            incidencia.repeticion_afectada_id,
            repeticion.pk
        )

        self.assertEqual(
            incidencia.preparacion_id,
            preparacion.pk
        )

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        self.assertEqual(
            obtener_estado_operativo_preparacion(preparacion),
            Preparacion.Estado.PREPARACION
        )

        self.assertEqual(
            RepeticionPreparacion.objects.filter(
                pk=repeticion.pk
            ).values().get(),
            intento_antes
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        respuesta = self.ejecutar_entrega_prueba(pedido)

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertFalse(
            Entrega.objects.filter(pedido=pedido).exists()
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-142: OK. Incidencia sobre repeticion lista registrada.')

    # =================================================
    # D6-143: CONTINUAR UNA REPETICION APTA
    # =================================================

    def test_D6_143_continuar_repeticion(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            repeticion, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba(
            finalizar=True,
            tipo='equipo'
        )

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        repeticion_antes = RepeticionPreparacion.objects.filter(
            pk=repeticion.pk
        ).values().get()

        estado_antes = self.obtener_estado_repeticiones()

        with self.assertRaises(ErrorIncidencia):

            resolver_incidencia_continuar(
                incidencia.pk,
                self.administrador,
                'Producto inspeccionado.',
                producto_apto=False
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        incidencia, modificada = resolver_incidencia_continuar(
            incidencia.pk,
            self.administrador,
            'Producto inspeccionado y apto.',
            producto_apto=True
        )

        self.assertTrue(modificada)

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.CONTINUAR
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            RepeticionPreparacion.objects.filter(
                pk=repeticion.pk
            ).values().get(),
            repeticion_antes
        )

        estado_antes = self.obtener_estado_repeticiones()

        repetida, modificada = resolver_incidencia_continuar(
            incidencia.pk,
            self.administrador,
            'Producto inspeccionado y apto.',
            producto_apto=True
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            incidencia.pk
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        respuesta = self.ejecutar_entrega_prueba(pedido)

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-143: OK. Repeticion apta autorizada y entregada.')

    # =================================================
    # D6-144: REPETICIONES SUCESIVAS Y ENTREGA
    # =================================================

    def test_D6_144_repeticiones_sucesivas(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            primera, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba(
            finalizar=True
        )

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        inicio_primera = primera.fecha_inicio

        fin_primera = primera.fecha_fin

        segunda, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        primera.refresh_from_db()

        self.assertEqual(
            primera.estado,
            RepeticionPreparacion.Estado.CANCELADA
        )

        self.assertIsNotNone(
            primera.fecha_cancelacion
        )

        self.assertEqual(
            primera.fecha_inicio,
            inicio_primera
        )

        self.assertEqual(
            primera.fecha_fin,
            fin_primera
        )

        self.assertEqual(
            segunda.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        self.assertEqual(
            segunda.incidencia_origen.repeticion_afectada_id,
            primera.pk
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.assertEqual(
            [
                repeticion.pk
                for repeticion in obtener_cadena_repeticiones(
                    preparacion
                )
            ],
            [primera.pk, segunda.pk]
        )

        self.abastecer_lote_repeticion_prueba(100)

        segunda, iniciada = iniciar_repeticion(
            segunda.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        segunda, modificada = finalizar_repeticion(
            segunda.pk,
            cocinero
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        # Los tres intentos deben tener consumos
        # separados de 80 gramos cada uno.

        original = MovimientoInventario.objects.get(
            preparacion=preparacion
        )

        consumo_primera = MovimientoInventario.objects.get(
            repeticion=primera
        )

        consumo_segunda = MovimientoInventario.objects.get(
            repeticion=segunda
        )

        self.assertEqual(
            original.cantidad
            + consumo_primera.cantidad
            + consumo_segunda.cantidad,
            Decimal('-240.000')
        )

        self.assertCountEqual(
            [
                original.cantidad,
                consumo_primera.cantidad,
                consumo_segunda.cantidad
            ],
            [
                Decimal('-80.000'),
                Decimal('-80.000'),
                Decimal('-80.000')
            ]
        )

        # Todos los movimientos anteriores
        # deben seguir exactamente iguales.

        for registro in movimientos_antes:

            self.assertEqual(
                MovimientoInventario.objects.filter(
                    pk=registro['id']
                ).values().get(),
                registro
            )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        respuesta = self.ejecutar_entrega_prueba(pedido)

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            pedido.total,
            Decimal('50.00')
        )

        self.assertEqual(
            Preparacion.objects.filter(
                detalle__pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            VentaCaja.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.assertEqual(
            Entrega.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.verificar_inventario(
            fisica=60,
            reservada=0,
            disponible=60
        )

        print('\nD6-144: OK. Tres intentos y una sola unidad entregada.')

    # =================================================
    # D6-145: BLOQUEOS Y STOCK INSUFICIENTE
    # =================================================

    def test_D6_145_repeticion_sucesiva_insuficiente(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            primera, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba()

        estado_antes = self.obtener_estado_repeticiones()

        with self.assertRaises(ErrorRepeticion):

            finalizar_repeticion(
                primera.pk,
                cocinero
            )

        with self.assertRaises(ErrorIncidencia):

            resolver_incidencia_continuar(
                incidencia.pk,
                self.administrador,
                'Continuar producto derramado.',
                producto_apto=True
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        segunda, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_repeticiones()

        # El intento nuevo no puede reportar una
        # incidencia de preparacion sin haber iniciado.

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_repeticion_prueba(
                segunda,
                cocinero
            )

        with self.assertRaisesRegex(
            ErrorRepeticion,
            'Inventario disponible insuficiente'
        ):

            iniciar_repeticion(
                segunda.pk,
                cocinero
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        segunda.refresh_from_db()
        primera.refresh_from_db()

        self.assertEqual(
            primera.estado,
            RepeticionPreparacion.Estado.CANCELADA
        )

        self.assertEqual(
            segunda.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        self.assertIsNone(segunda.fecha_inicio)

        self.assertFalse(
            MovimientoInventario.objects.filter(
                repeticion=segunda
            ).exists()
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        self.abastecer_lote_repeticion_prueba(100)

        segunda, iniciada = iniciar_repeticion(
            segunda.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        self.verificar_inventario(
            fisica=60,
            reservada=0,
            disponible=60
        )

        print('\nD6-145: OK. Intento sucesivo protegido por disponibilidad.')

    # =================================================
    # D6-146: IDEMPOTENCIA E INTENTOS DESCARTADOS
    # =================================================

    def test_D6_146_reintentos_incidencias_sucesivas(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original, primera
        ) = self.preparar_repeticion_iniciada_prueba()

        clave = uuid4()

        incidencia, creada = (
            self.reportar_incidencia_repeticion_prueba(
                primera,
                cocinero,
                clave=clave
            )
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_repeticiones()

        repetida, creada = (
            self.reportar_incidencia_repeticion_prueba(
                primera,
                cocinero,
                clave=clave
            )
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            incidencia.pk
        )

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_repeticion_prueba(
                primera,
                cocinero,
                clave=clave,
                tipo='equipo'
            )

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_repeticion_prueba(
                primera,
                cocinero
            )

        # No reutilizar una clave de un intento
        # adicional como si fuera el original.

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_prueba(
                preparacion,
                cocinero,
                clave=clave,
                tipo='derrame',
                descripcion='El intento adicional se derramó.'
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        segunda, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        estado_antes = self.obtener_estado_repeticiones()

        # Recuperar una solicitud anterior es valido,
        # pero modificar un intento descartado no.

        repetida, creada = (
            self.reportar_incidencia_repeticion_prueba(
                primera,
                cocinero,
                clave=clave
            )
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            incidencia.pk
        )

        repetida, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertFalse(creada)

        self.assertEqual(
            repetida.pk,
            segunda.pk
        )

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_repeticion_prueba(
                primera,
                cocinero,
                clave=uuid4()
            )

        with self.assertRaises(ErrorRepeticion):

            iniciar_repeticion(
                primera.pk,
                cocinero
            )

        with self.assertRaises(ErrorRepeticion):

            finalizar_repeticion(
                primera.pk,
                cocinero
            )

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_repeticion_prueba(
                segunda,
                cocinero,
                clave=clave
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-146: OK. Reintentos e intentos descartados protegidos.')


    # =================================================
    # D6-147: INCONSISTENCIAS EN CADENA Y CONSUMOS
    # =================================================

    def test_D6_147_cadena_repeticiones_inconsistente(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            primera, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba()

        segunda, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        self.abastecer_lote_repeticion_prueba(100)

        segunda, iniciada = iniciar_repeticion(
            segunda.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        segunda, modificada = finalizar_repeticion(
            segunda.pk,
            cocinero
        )

        self.assertTrue(modificada)

        # =============================================
        # SIMULAR UNA CADENA ALTERADA
        # =============================================

        IncidenciaPreparacion.objects.filter(
            pk=incidencia.pk
        ).update(
            repeticion_afectada=None
        )

        estado_antes = self.obtener_estado_repeticiones()

        with self.assertRaises(ErrorRepeticion):

            obtener_cadena_repeticiones(
                preparacion
            )

        self.assertEqual(
            obtener_estado_operativo_preparacion(preparacion),
            Preparacion.Estado.PREPARACION
        )

        respuesta = self.ejecutar_entrega_prueba(pedido)

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        IncidenciaPreparacion.objects.filter(
            pk=incidencia.pk
        ).update(
            repeticion_afectada=primera
        )

        # =============================================
        # ALTERAR CONSUMO DE UN INTENTO DESCARTADO
        # =============================================

        movimiento = MovimientoInventario.objects.get(
            repeticion=primera
        )

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=Decimal('-79.000'),
            existencia_posterior=(
                movimiento.existencia_anterior
                - Decimal('79.000')
            )
        )

        estado_antes = self.obtener_estado_repeticiones()

        respuesta = self.ejecutar_entrega_prueba(pedido)

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertFalse(
            Entrega.objects.filter(pedido=pedido).exists()
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        # Restaurar la informacion alterada en la prueba.

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=movimiento.cantidad,
            existencia_posterior=movimiento.existencia_posterior
        )

        respuesta = self.ejecutar_entrega_prueba(pedido)

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        self.verificar_inventario(
            fisica=60,
            reservada=0,
            disponible=60
        )

        print('\nD6-147: OK. Cadena y consumos historicos verificados.')

    # =================================================
    # D6-148: ROLLBACK DE AUTORIZACION SUCESIVA
    # =================================================

    def test_D6_148_autorizar_repeticion_sucesiva_rollback(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            primera, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba()

        estado_antes = self.obtener_estado_repeticiones()

        guardar_original = RepeticionPreparacion.save

        def guardar_y_fallar(instancia, *args, **kwargs):

            guardar_original(
                instancia,
                *args,
                **kwargs
            )

            if instancia.incidencia_origen_id == incidencia.pk:

                self.assertEqual(
                    RepeticionPreparacion.objects.get(
                        pk=primera.pk
                    ).estado,
                    RepeticionPreparacion.Estado.CANCELADA
                )

                self.assertEqual(
                    IncidenciaPreparacion.objects.get(
                        pk=incidencia.pk
                    ).estado,
                    IncidenciaPreparacion.Estado.RESUELTA
                )

                raise RuntimeError(
                    'Fallo simulado al autorizar intento sucesivo'
                )

        with patch.object(
            RepeticionPreparacion,
            'save',
            new=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado al autorizar intento sucesivo'
            ):

                self.autorizar_repeticion_prueba(
                    incidencia
                )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        primera.refresh_from_db()
        incidencia.refresh_from_db()

        self.assertEqual(
            primera.estado,
            RepeticionPreparacion.Estado.PREPARACION
        )

        self.assertIsNone(
            primera.fecha_cancelacion
        )

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        self.assertFalse(
            RepeticionPreparacion.objects.filter(
                incidencia_origen=incidencia
            ).exists()
        )

        segunda, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        primera.refresh_from_db()

        self.assertEqual(
            primera.estado,
            RepeticionPreparacion.Estado.CANCELADA
        )

        self.assertEqual(
            segunda.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-148: OK. Rollback completo de autorizacion sucesiva.')


    # =================================================
    # D6-149: INCIDENCIA DE REPETICION VS ENTREGA
    # =================================================

    def test_D6_149_incidencia_repeticion_vs_entrega(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        clave = uuid4()

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        def reportar():

            try:

                incidencia, creada = (
                    self.reportar_incidencia_repeticion_prueba(
                        repeticion,
                        cocinero,
                        clave=clave
                    )
                )

                return 'registrada', incidencia.pk

            except ErrorIncidencia as error:

                return 'rechazada', str(error)

        def entregar():

            respuesta = self.ejecutar_entrega_prueba(
                pedido
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_reporte, resultado_entrega = (
            self.ejecutar_simultaneamente(
                reportar,
                entregar
            )
        )

        pedido.refresh_from_db()

        if resultado_reporte[0] == 'registrada':

            self.assertEqual(
                resultado_entrega[0],
                409
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.PREPARACION
            )

            self.assertEqual(
                IncidenciaPreparacion.objects.filter(
                    repeticion_afectada=repeticion,
                    estado=IncidenciaPreparacion.Estado.PENDIENTE
                ).count(),
                1
            )

            self.assertFalse(
                Entrega.objects.filter(pedido=pedido).exists()
            )

        else:

            self.assertEqual(
                resultado_reporte[0],
                'rechazada'
            )

            self.assertEqual(
                resultado_entrega[0],
                201,
                resultado_entrega[1]
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.ENTREGADO
            )

            self.assertFalse(
                IncidenciaPreparacion.objects.filter(
                    repeticion_afectada=repeticion
                ).exists()
            )

            self.assertEqual(
                Entrega.objects.filter(pedido=pedido).count(),
                1
            )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-149: OK. Reporte de repeticion y entrega sincronizados.')

        print(
            'Reporte:',
            resultado_reporte[0],
            '| Entrega:',
            resultado_entrega[0]
        )

    # =================================================
    # D6-150: AUTORIZACION SUCESIVA SIMULTANEA
    # =================================================

    def test_D6_150_autorizacion_sucesiva_concurrente(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            primera, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba()

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        def autorizar():

            resultado, creada = (
                self.autorizar_repeticion_prueba(
                    incidencia
                )
            )

            return resultado.pk, creada

        primero, segundo = self.ejecutar_simultaneamente(
            autorizar,
            autorizar
        )

        self.assertEqual(
            primero[0],
            segundo[0]
        )

        self.assertCountEqual(
            [primero[1], segundo[1]],
            [True, False]
        )

        primera.refresh_from_db()

        self.assertEqual(
            primera.estado,
            RepeticionPreparacion.Estado.CANCELADA
        )

        nueva = RepeticionPreparacion.objects.get(
            incidencia_origen=incidencia
        )

        self.assertEqual(
            nueva.pk,
            primero[0]
        )

        self.assertEqual(
            nueva.estado,
            RepeticionPreparacion.Estado.AUTORIZADA
        )

        self.assertEqual(
            RepeticionPreparacion.objects.filter(
                incidencia_origen__preparacion=preparacion
            ).count(),
            2
        )

        self.assertEqual(
            [
                repeticion.pk
                for repeticion in obtener_cadena_repeticiones(
                    preparacion
                )
            ],
            [primera.pk, nueva.pk]
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-150: OK. Autorizacion sucesiva sin duplicados.')

        print('Resultados:', primero, segundo)

    # =================================================
    # D6-151: CONTINUAR VS AUTORIZAR OTRO INTENTO
    # =================================================

    def test_D6_151_resoluciones_sucesivas_concurrentes(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            primera, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba(
            finalizar=True,
            tipo='equipo'
        )

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        def continuar():

            try:

                resultado, modificada = (
                    resolver_incidencia_continuar(
                        incidencia.pk,
                        self.administrador,
                        'Producto inspeccionado y apto.',
                        producto_apto=True
                    )
                )

                return 'aceptada', resultado.pk

            except ErrorIncidencia as error:

                return 'rechazada', str(error)

        def repetir():

            try:

                resultado, creada = (
                    self.autorizar_repeticion_prueba(
                        incidencia
                    )
                )

                return 'aceptada', resultado.pk

            except ErrorIncidencia as error:

                return 'rechazada', str(error)

        resultado_continuar, resultado_repetir = (
            self.ejecutar_simultaneamente(
                continuar,
                repetir
            )
        )

        self.assertCountEqual(
            [
                resultado_continuar[0],
                resultado_repetir[0]
            ],
            [
                'aceptada',
                'rechazada'
            ]
        )

        incidencia.refresh_from_db()
        primera.refresh_from_db()
        pedido.refresh_from_db()

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.RESUELTA
        )

        if resultado_continuar[0] == 'aceptada':

            self.assertEqual(
                incidencia.resolucion,
                IncidenciaPreparacion.Resolucion.CONTINUAR
            )

            self.assertEqual(
                primera.estado,
                RepeticionPreparacion.Estado.LISTA
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.LISTO
            )

            self.assertFalse(
                RepeticionPreparacion.objects.filter(
                    incidencia_origen=incidencia
                ).exists()
            )

        else:

            self.assertEqual(
                incidencia.resolucion,
                IncidenciaPreparacion.Resolucion.REPETIR
            )

            self.assertEqual(
                primera.estado,
                RepeticionPreparacion.Estado.CANCELADA
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.PREPARACION
            )

            nueva = RepeticionPreparacion.objects.get(
                incidencia_origen=incidencia
            )

            self.assertEqual(
                nueva.estado,
                RepeticionPreparacion.Estado.AUTORIZADA
            )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-151: OK. Resoluciones administrativas incompatibles protegidas.')

        print(
            'Continuar:',
            resultado_continuar[0],
            '| Repetir:',
            resultado_repetir[0]
        )

    # =================================================
    # D.6.4.4.3.3.3: CANCELACION DE REPETICIONES
    # =================================================

    def solicitar_cancelacion_repeticion_prueba(self, pedido):

        solicitud, creada = solicitar_cancelacion_total(
            pedido.pk,
            pedido.cajero,
            'El cliente solicita cancelar su pedido.'
        )

        self.assertTrue(creada)

        return solicitud

    def verificar_repeticion_cancelada_prueba(
        self,
        repeticion,
        iniciada
    ):

        repeticion.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.CANCELADA
        )

        self.assertIsNotNone(
            repeticion.fecha_cancelacion
        )

        self.assertGreaterEqual(
            repeticion.fecha_cancelacion,
            repeticion.fecha_autorizacion
        )

        if iniciada:

            self.assertIsNotNone(
                repeticion.responsable_id
            )

            self.assertIsNotNone(
                repeticion.fecha_inicio
            )

            self.assertGreaterEqual(
                repeticion.fecha_cancelacion,
                repeticion.fecha_inicio
            )

            self.assertTrue(
                MovimientoInventario.objects.filter(
                    repeticion=repeticion
                ).exists()
            )

        else:

            self.assertIsNone(
                repeticion.responsable_id
            )

            self.assertIsNone(
                repeticion.fecha_inicio
            )

            self.assertIsNone(
                repeticion.fecha_fin
            )

            self.assertFalse(
                MovimientoInventario.objects.filter(
                    repeticion=repeticion
                ).exists()
            )

    def verificar_historial_cancelado_prueba(
        self,
        preparacion,
        cantidad_repeticiones
    ):

        preparacion.refresh_from_db()

        repeticiones = validar_repeticiones_canceladas(
            preparacion
        )

        self.assertEqual(
            len(repeticiones),
            cantidad_repeticiones
        )

        self.assertTrue(
            all(
                repeticion.estado
                == RepeticionPreparacion.Estado.CANCELADA
                for repeticion in repeticiones
            )
        )

    # =================================================
    # D6-152: CANCELAR REPETICION SIN INICIAR
    # =================================================

    def test_D6_152_cancelar_repeticion_autorizada(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        venta_antes = VentaCaja.objects.filter(
            pedido=pedido
        ).values().get()

        solicitud = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        destinos = {
            str(preparacion.pk): (
                'Producto original descartado; repetición sin iniciar.'
            )
        }

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos=destinos
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.verificar_repeticion_cancelada_prueba(
            repeticion,
            iniciada=False
        )

        self.verificar_historial_cancelado_prueba(
            preparacion,
            cantidad_repeticiones=1
        )

        # Conservar la autorizacion historica de repetir.

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.REPETIR,
            'Producto afectado descartado.'
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.assertEqual(
            VentaCaja.objects.filter(
                pedido=pedido
            ).values().get(),
            venta_antes
        )

        estado_antes = self.obtener_estado_repeticiones()

        # Una segunda aprobacion identica no debe
        # modificar la fecha de cancelacion.

        repetida, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos=destinos
            )
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            solicitud.pk
        )

        with self.assertRaises(ErrorRepeticion):

            iniciar_repeticion(
                repeticion.pk,
                cocinero
            )

        with self.assertRaises(ErrorRepeticion):

            finalizar_repeticion(
                repeticion.pk,
                cocinero
            )

        with self.assertRaises(ErrorIncidencia):

            self.reportar_incidencia_repeticion_prueba(
                repeticion,
                cocinero
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print(
            '\nD6-152: OK. Repeticion autorizada cancelada sin consumo.'
        )

    # =================================================
    # D6-153: CANCELAR REPETICION CON INCIDENCIA
    # =================================================

    def test_D6_153_cancelar_repeticion_iniciada(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            repeticion, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba()

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        inicio_original = repeticion.fecha_inicio

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        solicitud = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        destino = 'Producto de la repetición descartado.'

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos={
                    str(preparacion.pk): destino
                }
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.verificar_repeticion_cancelada_prueba(
            repeticion,
            iniciada=True
        )

        self.assertEqual(
            repeticion.fecha_inicio,
            inicio_original
        )

        self.assertIsNone(
            repeticion.fecha_fin
        )

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.CANCELAR,
            destino
        )

        self.assertEqual(
            incidencia.motivo_resolucion,
            solicitud.motivo_resolucion
        )

        self.verificar_incidencia_resuelta(
            incidencia_original,
            IncidenciaPreparacion.Resolucion.REPETIR,
            'Producto afectado descartado.'
        )

        self.verificar_historial_cancelado_prueba(
            preparacion,
            cantidad_repeticiones=1
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.assertFalse(
            Entrega.objects.filter(
                pedido=pedido
            ).exists()
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print(
            '\nD6-153: OK. Repeticion iniciada e incidencia canceladas.'
        )

    # =================================================
    # D6-154: CANCELACION PARCIAL DE UNIDAD REPETIDA
    # =================================================

    def test_D6_154_cancelacion_parcial_repeticion(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        incidencia_original, creada = (
            self.reportar_incidencia_prueba(
                primera,
                cocinero
            )
        )

        self.assertTrue(creada)

        repeticion, creada = self.autorizar_repeticion_prueba(
            incidencia_original
        )

        self.assertTrue(creada)

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        incidencia, creada = (
            self.reportar_incidencia_repeticion_prueba(
                repeticion,
                cocinero
            )
        )

        self.assertTrue(creada)

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        self.verificar_inventario(
            fisica=40,
            reservada=30,
            disponible=10
        )

        solicitud, creada = self.solicitar_parcial_prueba(
            pedido,
            [primera]
        )

        self.assertTrue(creada)

        destino = 'Producto repetido descartado.'

        solicitud, modificada = self.aprobar_parcial_prueba(
            solicitud,
            destinos={
                str(primera.pk): destino
            }
        )

        self.assertTrue(modificada)

        primera.refresh_from_db()
        segunda.refresh_from_db()
        pedido.refresh_from_db()

        self.assertTrue(primera.cancelada)

        self.assertFalse(segunda.cancelada)

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PENDIENTE
        )

        self.verificar_repeticion_cancelada_prueba(
            repeticion,
            iniciada=True
        )

        self.verificar_historial_cancelado_prueba(
            primera,
            cantidad_repeticiones=1
        )

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.CANCELAR,
            destino
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=30,
            disponible=10
        )

        # Reintentar la aprobacion de la cancelacion.

        estado_antes = self.obtener_estado_repeticiones()

        repetida, modificada = self.aprobar_parcial_prueba(
            solicitud,
            destinos={
                str(primera.pk): destino
            }
        )

        self.assertFalse(modificada)

        self.assertEqual(
            repetida.pk,
            solicitud.pk
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        # Preparar la unidad que permanece activa.

        for accion in ('iniciar', 'finalizar'):

            self.verificar_accion_cocina_ok(
                segunda,
                accion,
                cocinero
            )

        pedido.refresh_from_db()
        reserva.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CERRADA
        )

        # Verificar que incluso el consumo de la
        # unidad cancelada sea revisado al entregar.

        movimiento = MovimientoInventario.objects.get(
            repeticion=repeticion
        )

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=Decimal('-29.000'),
            existencia_posterior=(
                movimiento.existencia_anterior
                - Decimal('29.000')
            )
        )

        estado_antes = self.obtener_estado_repeticiones()

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            409,
            respuesta.content.decode()
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        # Restaurar el movimiento de prueba.

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=movimiento.cantidad,
            existencia_posterior=movimiento.existencia_posterior
        )

        respuesta = self.ejecutar_entrega_prueba(
            pedido
        )

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            pedido.total,
            Decimal('100.00')
        )

        self.assertEqual(
            Preparacion.objects.filter(
                detalle__pedido=pedido,
                cancelada=False
            ).count(),
            1
        )

        self.assertEqual(
            Entrega.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.verificar_inventario(
            fisica=10,
            reservada=0,
            disponible=10
        )

        print(
            '\nD6-154: OK. Unidad repetida cancelada y unidad restante entregada.'
        )

    # =================================================
    # D6-155: CANCELAR CADENA DE REPETICIONES
    # =================================================

    def test_D6_155_cancelar_repeticiones_sucesivas(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            primera, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba(
            finalizar=True
        )

        segunda, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        primera.refresh_from_db()

        primera_antes = RepeticionPreparacion.objects.filter(
            pk=primera.pk
        ).values().get()

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        solicitud = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos={
                    str(preparacion.pk): (
                        'Intentos anteriores descartados; '
                        'última repetición sin iniciar.'
                    )
                }
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.verificar_repeticion_cancelada_prueba(
            primera,
            iniciada=True
        )

        self.verificar_repeticion_cancelada_prueba(
            segunda,
            iniciada=False
        )

        self.verificar_historial_cancelado_prueba(
            preparacion,
            cantidad_repeticiones=2
        )

        # No volver a modificar el intento que
        # fue descartado anteriormente.

        self.assertEqual(
            RepeticionPreparacion.objects.filter(
                pk=primera.pk
            ).values().get(),
            primera_antes
        )

        self.verificar_incidencia_resuelta(
            incidencia_original,
            IncidenciaPreparacion.Resolucion.REPETIR,
            'Producto afectado descartado.'
        )

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.REPETIR,
            'Producto afectado descartado.'
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.assertFalse(
            MovimientoInventario.objects.filter(
                repeticion=segunda
            ).exists()
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print(
            '\nD6-155: OK. Cadena de repeticiones cancelada sin alterar historial.'
        )


    # =================================================
    # D6-156: RECHAZAR CANCELACION INCONSISTENTE
    # =================================================

    def test_D6_156_cancelar_consumo_inconsistente(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        solicitud = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        movimiento = MovimientoInventario.objects.get(
            repeticion=repeticion
        )

        # Simular una inconsistencia exclusivamente
        # dentro de la base temporal de pruebas.

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=Decimal('-79.000'),
            existencia_posterior=(
                movimiento.existencia_anterior
                - Decimal('79.000')
            )
        )

        estado_antes = self.obtener_estado_repeticiones()

        destinos = {
            str(preparacion.pk): 'Producto repetido descartado.'
        }

        with self.assertRaisesRegex(
            ErrorCancelacion,
            'no coincide con la receta histórica'
        ):

            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos=destinos
            )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        solicitud.refresh_from_db()
        repeticion.refresh_from_db()
        pedido.refresh_from_db()

        self.assertEqual(
            solicitud.estado,
            SolicitudCancelacionPedido.Estado.PENDIENTE
        )

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.PREPARACION
        )

        self.assertIsNone(
            repeticion.fecha_cancelacion
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        # Restaurar los datos de prueba.

        MovimientoInventario.objects.filter(
            pk=movimiento.pk
        ).update(
            cantidad=movimiento.cantidad,
            existencia_posterior=movimiento.existencia_posterior
        )

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos=destinos
            )
        )

        self.assertTrue(modificada)

        self.verificar_repeticion_cancelada_prueba(
            repeticion,
            iniciada=True
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print(
            '\nD6-156: OK. Cancelacion con consumo inconsistente rechazada.'
        )

    # =================================================
    # D6-157: ROLLBACK DE CANCELACION DE REPETICION
    # =================================================

    def test_D6_157_cancelacion_repeticion_rollback(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(
                cantidad=2
            )
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        incidencia_original, creada = (
            self.reportar_incidencia_prueba(
                primera,
                cocinero
            )
        )

        self.assertTrue(creada)

        repeticion, creada = self.autorizar_repeticion_prueba(
            incidencia_original
        )

        self.assertTrue(creada)

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        incidencia, creada = (
            self.reportar_incidencia_repeticion_prueba(
                repeticion,
                cocinero
            )
        )

        self.assertTrue(creada)

        solicitud = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        destinos = {
            str(primera.pk): 'Producto repetido descartado.'
        }

        estado_antes = self.obtener_estado_repeticiones()

        guardar_original = IncidenciaPreparacion.save

        def guardar_y_fallar(instancia, *args, **kwargs):

            guardar_original(
                instancia,
                *args,
                **kwargs
            )

            if (
                instancia.pk == incidencia.pk
                and instancia.resolucion
                == IncidenciaPreparacion.Resolucion.CANCELAR
            ):

                intento_actual = (
                    RepeticionPreparacion.objects.get(
                        pk=repeticion.pk
                    )
                )

                self.assertEqual(
                    intento_actual.estado,
                    RepeticionPreparacion.Estado.CANCELADA
                )

                self.assertEqual(
                    Pedido.objects.get(
                        pk=pedido.pk
                    ).estado,
                    Pedido.Estado.CANCELADO
                )

                self.assertEqual(
                    reserva.detalles.get().cantidad_liberada,
                    Decimal('30.000')
                )

                raise RuntimeError(
                    'Fallo simulado al cancelar repetición'
                )

        with patch.object(
            IncidenciaPreparacion,
            'save',
            new=guardar_y_fallar
        ):

            with self.assertRaisesRegex(
                RuntimeError,
                'Fallo simulado al cancelar repetición'
            ):

                self.aprobar_solicitud_cancelacion(
                    solicitud,
                    destinos=destinos
                )

        # Revertir todas las modificaciones.

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        repeticion.refresh_from_db()
        incidencia.refresh_from_db()
        solicitud.refresh_from_db()
        pedido.refresh_from_db()
        reserva.refresh_from_db()

        self.assertEqual(
            repeticion.estado,
            RepeticionPreparacion.Estado.PREPARACION
        )

        self.assertIsNone(
            repeticion.fecha_cancelacion
        )

        self.assertEqual(
            incidencia.estado,
            IncidenciaPreparacion.Estado.PENDIENTE
        )

        self.assertEqual(
            solicitud.estado,
            SolicitudCancelacionPedido.Estado.PENDIENTE
        )

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        self.assertEqual(
            reserva.estado,
            ReservaInventario.Estado.CONFIRMADA
        )

        self.verificar_inventario(
            fisica=40,
            reservada=30,
            disponible=10
        )

        # Reintentar sin el fallo simulado.

        solicitud, modificada = (
            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos=destinos
            )
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.verificar_repeticion_cancelada_prueba(
            repeticion,
            iniciada=True
        )

        self.verificar_incidencia_resuelta(
            incidencia,
            IncidenciaPreparacion.Resolucion.CANCELAR,
            destinos[str(primera.pk)]
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print(
            '\nD6-157: OK. Rollback de cancelacion, repeticion e inventario.'
        )

    # =================================================
    # D6-158: CANCELAR VS INICIAR REPETICION
    # =================================================

    def test_D6_158_cancelar_vs_iniciar_repeticion(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        self.abastecer_lote_repeticion_prueba(100)

        solicitud = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        destinos = {
            str(preparacion.pk): (
                'Producto afectado descartado; '
                'cancelación del intento vigente.'
            )
        }

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        def iniciar():

            User = get_user_model()

            usuario = User.objects.get(
                pk=cocinero.pk
            )

            try:

                resultado, iniciada = iniciar_repeticion(
                    repeticion.pk,
                    usuario
                )

                return 'aceptada', resultado.pk

            except ErrorRepeticion as error:

                return 'rechazada', str(error)

        def cancelar():

            resultado, modificada = (
                self.aprobar_solicitud_cancelacion(
                    solicitud,
                    destinos=destinos
                )
            )

            return resultado.pk, modificada

        resultado_inicio, resultado_cancelacion = (
            self.ejecutar_simultaneamente(
                iniciar,
                cancelar
            )
        )

        self.assertEqual(
            resultado_cancelacion[0],
            solicitud.pk
        )

        self.assertTrue(
            resultado_cancelacion[1]
        )

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        if resultado_inicio[0] == 'aceptada':

            # El consumo ocurrio antes de cancelar.

            self.verificar_repeticion_cancelada_prueba(
                repeticion,
                iniciada=True
            )

            self.assertEqual(
                MovimientoInventario.objects.filter(
                    repeticion=repeticion
                ).count(),
                1
            )

            movimiento = MovimientoInventario.objects.get(
                repeticion=repeticion
            )

            self.assertEqual(
                movimiento.cantidad,
                Decimal('-80.000')
            )

            self.verificar_inventario(
                fisica=40,
                reservada=0,
                disponible=40
            )

        else:

            # La cancelacion ocurrio primero.

            self.assertEqual(
                resultado_inicio[0],
                'rechazada'
            )

            self.verificar_repeticion_cancelada_prueba(
                repeticion,
                iniciada=False
            )

            self.verificar_inventario(
                fisica=120,
                reservada=0,
                disponible=120
            )

        self.verificar_historial_cancelado_prueba(
            preparacion,
            cantidad_repeticiones=1
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.assertFalse(
            Entrega.objects.filter(
                pedido=pedido
            ).exists()
        )

        print(
            '\nD6-158: OK. Inicio y cancelacion concurrentes protegidos.'
        )

        print(
            'Inicio:',
            resultado_inicio[0],
            '| Cancelacion:',
            resultado_cancelacion[1]
        )

    # =================================================
    # D6-159: CANCELACION VS ENTREGA
    # =================================================

    def test_D6_159_cancelacion_repeticion_vs_entrega(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.LISTO
        )

        fecha_fin_original = repeticion.fecha_fin

        solicitud = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        destinos = {
            str(preparacion.pk): (
                'Producto repetido terminado y descartado '
                'por cancelación del cliente.'
            )
        }

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        def cancelar():

            try:

                resultado, modificada = (
                    self.aprobar_solicitud_cancelacion(
                        solicitud,
                        destinos=destinos
                    )
                )

                return 'aceptada', resultado.pk

            except ErrorCancelacion as error:

                return 'rechazada', str(error)

        def entregar():

            respuesta = self.ejecutar_entrega_prueba(
                pedido
            )

            return (
                respuesta.status_code,
                respuesta.json()
            )

        resultado_cancelacion, resultado_entrega = (
            self.ejecutar_simultaneamente(
                cancelar,
                entregar
            )
        )

        pedido.refresh_from_db()
        repeticion.refresh_from_db()
        solicitud.refresh_from_db()

        if resultado_cancelacion[0] == 'aceptada':

            self.assertEqual(
                resultado_entrega[0],
                409
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.CANCELADO
            )

            self.assertEqual(
                solicitud.estado,
                SolicitudCancelacionPedido.Estado.APROBADA
            )

            self.verificar_repeticion_cancelada_prueba(
                repeticion,
                iniciada=True
            )

            self.verificar_historial_cancelado_prueba(
                preparacion,
                cantidad_repeticiones=1
            )

            self.assertFalse(
                Entrega.objects.filter(
                    pedido=pedido
                ).exists()
            )

        else:

            self.assertEqual(
                resultado_cancelacion[0],
                'rechazada'
            )

            self.assertEqual(
                resultado_entrega[0],
                201,
                resultado_entrega[1]
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.ENTREGADO
            )

            self.assertEqual(
                solicitud.estado,
                SolicitudCancelacionPedido.Estado.PENDIENTE
            )

            self.assertEqual(
                repeticion.estado,
                RepeticionPreparacion.Estado.LISTA
            )

            self.assertIsNone(
                repeticion.fecha_cancelacion
            )

            self.assertEqual(
                Entrega.objects.filter(
                    pedido=pedido
                ).count(),
                1
            )

        self.assertEqual(
            repeticion.fecha_fin,
            fecha_fin_original
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.assertEqual(
            VentaCaja.objects.filter(
                pedido=pedido
            ).count(),
            1
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print(
            '\nD6-159: OK. Cancelacion y entrega concurrentes sincronizadas.'
        )

        print(
            'Cancelacion:',
            resultado_cancelacion[0],
            '| Entrega:',
            resultado_entrega[0]
        )

    # =================================================
    # D.6.4.4.4: INTEGRACION GENERAL DE INCIDENCIAS
    # Y REPETICIONES
    # =================================================

    def autorizar_unidad_integracion(self, preparacion, cocinero):

        incidencia, creada = self.reportar_incidencia_prueba(
            preparacion,
            cocinero
        )

        self.assertTrue(creada)

        repeticion, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        return incidencia, repeticion

    def verificar_entrega_integracion(self, pedido):

        respuesta = self.ejecutar_entrega_prueba(pedido)

        self.assertEqual(
            respuesta.status_code,
            201,
            respuesta.content.decode()
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.ENTREGADO
        )

        self.assertEqual(
            Entrega.objects.filter(pedido=pedido).count(),
            1
        )

        self.assertEqual(
            VentaCaja.objects.filter(pedido=pedido).count(),
            1
        )

    def iniciar_repeticion_concurrente_integracion(
        self,
        repeticion,
        cocinero
    ):

        usuario = get_user_model().objects.get(
            pk=cocinero.pk
        )

        try:

            resultado, iniciada = iniciar_repeticion(
                repeticion.pk,
                usuario
            )

            return 'aceptada', resultado.pk, iniciada

        except ErrorRepeticion as error:

            return 'rechazada', repeticion.pk, str(error)

    # =================================================
    # D6-160: REASIGNACION, REPETICION Y ENTREGA
    # =================================================

    def test_D6_160_integracion_reasignacion_entrega(self):

        (
            pedido, reserva, preparaciones,
            origen, lote_destino
        ) = self.preparar_reasignacion_real()

        preparacion = preparaciones[0]

        cocinero = self.crear_cocinero_prueba()

        operacion, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            uuid4()
        )

        self.assertTrue(creada)

        self.verificar_accion_cocina_ok(
            preparacion,
            'iniciar',
            cocinero
        )

        incidencia, repeticion = self.autorizar_unidad_integracion(
            preparacion,
            cocinero
        )

        lote_adicional = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='INTEGRACION-160',
            cantidad=100,
            dias_caducidad=90
        )

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        auditoria_antes = list(
            DetalleReasignacionReserva.objects.filter(
                reasignacion=operacion
            ).order_by('pk').values()
        )

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        consumos = {
            movimiento.lote_id: -movimiento.cantidad
            for movimiento in MovimientoInventario.objects.filter(
                repeticion=repeticion
            )
        }

        self.assertEqual(
            consumos,
            {
                lote_destino.pk: Decimal('20.000'),
                lote_adicional.pk: Decimal('60.000')
            }
        )

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        self.verificar_entrega_integracion(pedido)

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.assertEqual(
            list(
                DetalleReasignacionReserva.objects.filter(
                    reasignacion=operacion
                ).order_by('pk').values()
            ),
            auditoria_antes
        )

        origen.refresh_from_db()

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('80.000')
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=140,
            reservada=0,
            disponible=40
        )

        print('\nD6-160: OK. Reasignacion, repeticion y entrega integradas.')

    # =================================================
    # D6-161: REASIGNACION Y CANCELACION TOTAL
    # =================================================

    def test_D6_161_integracion_reasignacion_cancelacion(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(cantidad=2)
        )

        primera, segunda = preparaciones

        lote_destino = self.crear_lote_adicional(
            ingrediente=self.ingrediente,
            codigo='INTEGRACION-161',
            cantidad=100,
            dias_caducidad=60
        )

        self.vencer_lote_prueba(self.lote)

        operacion, creada = self.ejecutar_reasignacion_prueba(
            pedido,
            uuid4()
        )

        self.assertTrue(creada)

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        incidencia, repeticion = self.autorizar_unidad_integracion(
            primera,
            cocinero
        )

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        incidencia_adicional, creada = (
            self.reportar_incidencia_repeticion_prueba(
                repeticion,
                cocinero
            )
        )

        self.assertTrue(creada)

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=140,
            reservada=30,
            disponible=10
        )

        solicitud = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        destino = 'Producto repetido descartado.'

        solicitud, modificada = self.aprobar_solicitud_cancelacion(
            solicitud,
            destinos={
                str(primera.pk): destino
            }
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.verificar_repeticion_cancelada_prueba(
            repeticion,
            iniciada=True
        )

        self.verificar_incidencia_resuelta(
            incidencia_adicional,
            IncidenciaPreparacion.Resolucion.CANCELAR,
            destino
        )

        origen = reserva.detalles.get(lote=self.lote)

        destino_reserva = reserva.detalles.get(
            lote=lote_destino
        )

        self.assertEqual(
            origen.cantidad_reasignada,
            Decimal('60.000')
        )

        self.assertEqual(
            destino_reserva.cantidad_consumida,
            Decimal('30.000')
        )

        self.assertEqual(
            destino_reserva.cantidad_liberada,
            Decimal('30.000')
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.verificar_disponibilidad_reasignacion(
            fisica=140,
            reservada=0,
            disponible=40
        )

        print('\nD6-161: OK. Cancelacion posterior a reasignacion y repeticion.')

    # =================================================
    # D6-162: DIFERENTES INCIDENCIAS EN UN PEDIDO
    # =================================================

    def test_D6_162_integracion_incidencias_distintas(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(cantidad=2)
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        self.verificar_accion_cocina_ok(
            segunda,
            'iniciar',
            cocinero
        )

        incidencia_equipo, creada = self.reportar_incidencia_prueba(
            primera,
            cocinero,
            tipo='equipo'
        )

        self.assertTrue(creada)

        incidencia_derrame, creada = self.reportar_incidencia_prueba(
            segunda,
            cocinero,
            tipo='derrame'
        )

        self.assertTrue(creada)

        incidencia_equipo, modificada = resolver_incidencia_continuar(
            incidencia_equipo.pk,
            self.administrador,
            'Producto inspeccionado y apto.',
            producto_apto=True
        )

        self.assertTrue(modificada)

        repeticion, creada = self.autorizar_repeticion_prueba(
            incidencia_derrame
        )

        self.assertTrue(creada)

        self.verificar_accion_cocina_ok(
            primera,
            'finalizar',
            cocinero
        )

        pedido.refresh_from_db()

        self.assertEqual(
            pedido.estado,
            Pedido.Estado.PREPARACION
        )

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        self.verificar_entrega_integracion(pedido)

        self.assertFalse(
            RepeticionPreparacion.objects.filter(
                incidencia_origen__preparacion=primera
            ).exists()
        )

        self.assertEqual(
            IncidenciaPreparacion.objects.filter(
                preparacion__detalle__pedido=pedido,
                estado=IncidenciaPreparacion.Estado.RESUELTA
            ).count(),
            2
        )

        self.verificar_inventario(
            fisica=10,
            reservada=0,
            disponible=10
        )

        print('\nD6-162: OK. Incidencias distintas resueltas independientemente.')

    # =================================================
    # D6-163: REPETICIONES CONCURRENTES MISMO PEDIDO
    # =================================================

    def test_D6_163_repeticiones_concurrentes_mismo_pedido(self):

        cocinero_a = self.crear_cocinero_prueba(
            nombre='cocinero_integracion_a'
        )

        cocinero_b = self.crear_cocinero_prueba(
            nombre='cocinero_integracion_b'
        )

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(cantidad=2)
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero_a
        )

        self.verificar_accion_cocina_ok(
            segunda,
            'iniciar',
            cocinero_b
        )

        _, repeticion_a = self.autorizar_unidad_integracion(
            primera,
            cocinero_a
        )

        _, repeticion_b = self.autorizar_unidad_integracion(
            segunda,
            cocinero_b
        )

        # Quedan 40 g libres y cada repeticion requiere 30 g.

        resultado_a, resultado_b = self.ejecutar_simultaneamente(
            lambda: self.iniciar_repeticion_concurrente_integracion(
                repeticion_a,
                cocinero_a
            ),
            lambda: self.iniciar_repeticion_concurrente_integracion(
                repeticion_b,
                cocinero_b
            )
        )

        self.assertCountEqual(
            [resultado_a[0], resultado_b[0]],
            ['aceptada', 'rechazada']
        )

        self.verificar_inventario(
            fisica=10,
            reservada=0,
            disponible=10
        )

        self.abastecer_lote_repeticion_prueba(100)

        for repeticion, cocinero in (
            (repeticion_a, cocinero_a),
            (repeticion_b, cocinero_b)
        ):

            repeticion.refresh_from_db()

            if repeticion.estado == RepeticionPreparacion.Estado.AUTORIZADA:

                repeticion, iniciada = iniciar_repeticion(
                    repeticion.pk,
                    cocinero
                )

                self.assertTrue(iniciada)

            repeticion, modificada = finalizar_repeticion(
                repeticion.pk,
                cocinero
            )

            self.assertTrue(modificada)

            self.assertEqual(
                MovimientoInventario.objects.filter(
                    repeticion=repeticion
                ).count(),
                1
            )

        self.verificar_entrega_integracion(pedido)

        self.verificar_inventario(
            fisica=80,
            reservada=0,
            disponible=80
        )

        print('\nD6-163: OK. Repeticiones concurrentes del mismo pedido.')

    # =================================================
    # D6-164: REPETICIONES DE PEDIDOS DIFERENTES
    # =================================================

    def test_D6_164_repeticiones_concurrentes_distintos_pedidos(self):

        RecetaProducto.objects.filter(
            producto=self.producto
        ).update(
            cantidad=Decimal('30.000')
        )

        cliente, turno = self.preparar_pos()

        cocinero_a = self.crear_cocinero_prueba(
            nombre='cocinero_pedido_a'
        )

        cocinero_b = self.crear_cocinero_prueba(
            nombre='cocinero_pedido_b'
        )

        pedidos = []
        repeticiones = []

        for cocinero in (cocinero_a, cocinero_b):

            respuesta = cliente.post(
                '/api/pedidos/',
                self.crear_payload_pos(cantidad=1),
                format='json'
            )

            self.assertEqual(
                respuesta.status_code,
                201,
                respuesta.content.decode()
            )

            pedido = Pedido.objects.get(
                pk=respuesta.json()['pedido']['id']
            )

            preparacion = Preparacion.objects.get(
                detalle__pedido=pedido
            )

            self.verificar_accion_cocina_ok(
                preparacion,
                'iniciar',
                cocinero
            )

            _, repeticion = self.autorizar_unidad_integracion(
                preparacion,
                cocinero
            )

            pedidos.append(pedido)

            repeticiones.append(repeticion)

        resultado_a, resultado_b = self.ejecutar_simultaneamente(
            lambda: self.iniciar_repeticion_concurrente_integracion(
                repeticiones[0],
                cocinero_a
            ),
            lambda: self.iniciar_repeticion_concurrente_integracion(
                repeticiones[1],
                cocinero_b
            )
        )

        self.assertCountEqual(
            [resultado_a[0], resultado_b[0]],
            ['aceptada', 'rechazada']
        )

        self.verificar_inventario(
            fisica=10,
            reservada=0,
            disponible=10
        )

        self.abastecer_lote_repeticion_prueba(100)

        for pedido, repeticion, cocinero in zip(
            pedidos,
            repeticiones,
            (cocinero_a, cocinero_b)
        ):

            repeticion.refresh_from_db()

            if repeticion.estado == RepeticionPreparacion.Estado.AUTORIZADA:

                repeticion, iniciada = iniciar_repeticion(
                    repeticion.pk,
                    cocinero
                )

                self.assertTrue(iniciada)

            repeticion, modificada = finalizar_repeticion(
                repeticion.pk,
                cocinero
            )

            self.assertTrue(modificada)

            self.verificar_entrega_integracion(pedido)

        self.assertEqual(
            VentaCaja.objects.filter(
                pedido_id__in=[pedido.pk for pedido in pedidos]
            ).count(),
            2
        )

        self.verificar_inventario(
            fisica=80,
            reservada=0,
            disponible=80
        )

        print('\nD6-164: OK. Pedidos distintos sin doble compromiso de stock.')

    # =================================================
    # D6-165: ADMINISTRADORES DISTINTOS
    # =================================================

    def test_D6_165_resoluciones_administradores_distintos(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original,
            repeticion, incidencia
        ) = self.preparar_repeticion_con_incidencia_prueba(
            finalizar=True,
            tipo='equipo'
        )

        administrador_b = get_user_model().objects.create_user(
            username='admin_integracion_secundario',
            password='PruebaTemporal123!',
            is_staff=True
        )

        administrador_b.groups.add(
            self.administrador.groups.get(name='admin')
        )

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        def continuar():

            try:

                resultado, modificada = resolver_incidencia_continuar(
                    incidencia.pk,
                    self.administrador,
                    'Producto inspeccionado y apto.',
                    producto_apto=True
                )

                return 'aceptada'

            except ErrorIncidencia:

                return 'rechazada'

        def repetir():

            try:

                resultado, creada = autorizar_repeticion(
                    incidencia.pk,
                    administrador_b,
                    'Se requiere una nueva preparacion.',
                    'Producto descartado.'
                )

                return 'aceptada'

            except ErrorIncidencia:

                return 'rechazada'

        resultado_a, resultado_b = self.ejecutar_simultaneamente(
            continuar,
            repetir
        )

        self.assertCountEqual(
            [resultado_a, resultado_b],
            ['aceptada', 'rechazada']
        )

        incidencia.refresh_from_db()
        repeticion.refresh_from_db()
        pedido.refresh_from_db()

        if resultado_a == 'aceptada':

            self.assertEqual(
                incidencia.administrador_id,
                self.administrador.pk
            )

            self.assertEqual(
                incidencia.resolucion,
                IncidenciaPreparacion.Resolucion.CONTINUAR
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.LISTO
            )

            self.assertEqual(
                repeticion.estado,
                RepeticionPreparacion.Estado.LISTA
            )

            self.assertFalse(
                RepeticionPreparacion.objects.filter(
                    incidencia_origen=incidencia
                ).exists()
            )

        else:

            self.assertEqual(
                incidencia.administrador_id,
                administrador_b.pk
            )

            self.assertEqual(
                incidencia.resolucion,
                IncidenciaPreparacion.Resolucion.REPETIR
            )

            self.assertEqual(
                pedido.estado,
                Pedido.Estado.PREPARACION
            )

            self.assertEqual(
                repeticion.estado,
                RepeticionPreparacion.Estado.CANCELADA
            )

            self.assertEqual(
                RepeticionPreparacion.objects.filter(
                    incidencia_origen=incidencia,
                    estado=RepeticionPreparacion.Estado.AUTORIZADA
                ).count(),
                1
            )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-165: OK. Dos administradores sin resoluciones incompatibles.')

    # =================================================
    # D6-166: CANCELACION TOTAL DESPUES DE PARCIAL
    # =================================================

    def test_D6_166_cancelacion_total_despues_repeticion_parcial(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(cantidad=2)
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        incidencia, repeticion = self.autorizar_unidad_integracion(
            primera,
            cocinero
        )

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        parcial, creada = self.solicitar_parcial_prueba(
            pedido,
            [primera]
        )

        self.assertTrue(creada)

        parcial, modificada = self.aprobar_parcial_prueba(
            parcial,
            destinos={
                str(primera.pk): 'Producto repetido descartado.'
            }
        )

        self.assertTrue(modificada)

        repeticion_antes = RepeticionPreparacion.objects.filter(
            pk=repeticion.pk
        ).values().get()

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        total = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        total, modificada = self.aprobar_solicitud_cancelacion(
            total
        )

        self.assertTrue(modificada)

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            total
        )

        self.assertEqual(
            RepeticionPreparacion.objects.filter(
                pk=repeticion.pk
            ).values().get(),
            repeticion_antes
        )

        asignacion = reserva.detalles.get()

        self.assertEqual(
            asignacion.cantidad_consumida,
            Decimal('30.000')
        )

        self.assertEqual(
            asignacion.cantidad_liberada,
            Decimal('30.000')
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.assertEqual(
            SolicitudCancelacionPedido.objects.filter(
                pedido=pedido,
                estado=SolicitudCancelacionPedido.Estado.APROBADA
            ).count(),
            2
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-166: OK. Cancelacion total sin duplicar liberaciones.')

    # =================================================
    # D6-167: IDEMPOTENCIA DEL HISTORIAL CANCELADO
    # =================================================

    def test_D6_167_integracion_idempotencia_cancelacion(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original, primera
        ) = self.preparar_repeticion_iniciada_prueba()

        clave = uuid4()

        incidencia, creada = self.reportar_incidencia_repeticion_prueba(
            primera,
            cocinero,
            clave=clave
        )

        self.assertTrue(creada)

        segunda, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertTrue(creada)

        solicitud = self.solicitar_cancelacion_repeticion_prueba(
            pedido
        )

        destinos = {
            str(preparacion.pk): 'Cadena de intentos cancelada.'
        }

        solicitud, modificada = self.aprobar_solicitud_cancelacion(
            solicitud,
            destinos=destinos
        )

        self.assertTrue(modificada)

        estado_antes = self.obtener_estado_repeticiones()

        recuperada, creada = self.reportar_incidencia_repeticion_prueba(
            primera,
            cocinero,
            clave=clave
        )

        self.assertFalse(creada)

        self.assertEqual(
            recuperada.pk,
            incidencia.pk
        )

        recuperada, creada = self.autorizar_repeticion_prueba(
            incidencia
        )

        self.assertFalse(creada)

        self.assertEqual(
            recuperada.pk,
            segunda.pk
        )

        recuperada, modificada = self.aprobar_solicitud_cancelacion(
            solicitud,
            destinos=destinos
        )

        self.assertFalse(modificada)

        self.assertEqual(
            recuperada.pk,
            solicitud.pk
        )

        with self.assertRaises(ErrorRepeticion):

            iniciar_repeticion(
                segunda.pk,
                cocinero
            )

        with self.assertRaises(ErrorCancelacion):

            self.aprobar_solicitud_cancelacion(
                solicitud,
                destinos={
                    str(preparacion.pk): 'Destino diferente.'
                }
            )

        self.verificar_historial_cancelado_prueba(
            preparacion,
            cantidad_repeticiones=2
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-167: OK. Historial cancelado e idempotencia conservados.')

    # =================================================
    # D6-168: RELACIONES ENTRE INTENTOS Y UNIDADES
    # =================================================

    def test_D6_168_integridad_relaciones_repeticiones(self):

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(cantidad=2)
        )

        primera, segunda = preparaciones

        self.verificar_accion_cocina_ok(
            primera,
            'iniciar',
            cocinero
        )

        self.verificar_accion_cocina_ok(
            segunda,
            'iniciar',
            cocinero
        )

        # Actualizar los objetos desde la base de datos.

        primera.refresh_from_db()
        segunda.refresh_from_db()

        self.assertEqual(
            primera.responsable_id,
            cocinero.pk
        )

        self.assertEqual(
            segunda.responsable_id,
            cocinero.pk
        )

        incidencia_a, repeticion_a = self.autorizar_unidad_integracion(
            primera,
            cocinero
        )

        incidencia_b, repeticion_b = self.autorizar_unidad_integracion(
            segunda,
            cocinero
        )

        # Simular una relacion incorrecta entre unidades
        # exclusivamente dentro de la base de pruebas.

        IncidenciaPreparacion.objects.filter(
            pk=incidencia_b.pk
        ).update(
            repeticion_afectada=repeticion_a
        )

        estado_antes = self.obtener_estado_repeticiones()

        try:

            with self.assertRaisesRegex(
                ErrorRepeticion,
                'La cadena de repeticiones presenta relaciones inconsistentes'
            ):

                obtener_cadena_repeticiones(segunda)

            with self.assertRaisesRegex(
                ErrorRepeticion,
                'La cadena de repeticiones presenta relaciones inconsistentes'
            ):

                iniciar_repeticion(
                    repeticion_b.pk,
                    cocinero
                )

            self.assertEqual(
                self.obtener_estado_repeticiones(),
                estado_antes
            )

        finally:

            IncidenciaPreparacion.objects.filter(
                pk=incidencia_b.pk
            ).update(
                repeticion_afectada=None
            )

        # Recuperar nuevamente los registros restaurados.

        primera.refresh_from_db()
        segunda.refresh_from_db()
        incidencia_b.refresh_from_db()

        self.assertIsNone(
            incidencia_b.repeticion_afectada_id
        )

        self.assertEqual(
            [item.pk for item in obtener_cadena_repeticiones(primera)],
            [repeticion_a.pk]
        )

        self.assertEqual(
            [item.pk for item in obtener_cadena_repeticiones(segunda)],
            [repeticion_b.pk]
        )

        self.abastecer_lote_repeticion_prueba(100)

        for repeticion in (repeticion_a, repeticion_b):

            repeticion, iniciada = iniciar_repeticion(
                repeticion.pk,
                cocinero
            )

            self.assertTrue(iniciada)

            repeticion, modificada = finalizar_repeticion(
                repeticion.pk,
                cocinero
            )

            self.assertTrue(modificada)

        self.verificar_entrega_integracion(pedido)

        self.verificar_inventario(
            fisica=80,
            reservada=0,
            disponible=80
        )

        print('\nD6-168: OK. Relaciones cruzadas incorrectas detectadas.')

    # =================================================
    # D6-169: INTEGRACION COMPLETA MULTIINGREDIENTE
    # =================================================

    def test_D6_169_integracion_completa_multiingrediente(self):

        ingrediente_adicional = self.crear_ingrediente_adicional(
            cantidad_receta=15
        )

        lote_adicional = self.crear_lote_adicional(
            ingrediente=ingrediente_adicional,
            codigo='INTEGRACION-169',
            cantidad=100,
            dias_caducidad=60
        )

        cocinero = self.crear_cocinero_prueba()

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        preparacion = preparaciones[0]

        venta_antes = VentaCaja.objects.filter(
            pedido=pedido
        ).values().get()

        turnos_antes = list(
            TurnoCaja.objects.order_by('pk').values()
        )

        self.verificar_accion_cocina_ok(
            preparacion,
            'iniciar',
            cocinero
        )

        incidencia, repeticion = self.autorizar_unidad_integracion(
            preparacion,
            cocinero
        )

        self.abastecer_lote_repeticion_prueba(100)

        reserva_antes = (
            self.obtener_reserva_original_repeticion(reserva)
        )

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        consumos_originales = {
            movimiento.lote_id: -movimiento.cantidad
            for movimiento in MovimientoInventario.objects.filter(
                preparacion=preparacion
            )
        }

        consumos_adicionales = {
            movimiento.lote_id: -movimiento.cantidad
            for movimiento in MovimientoInventario.objects.filter(
                repeticion=repeticion
            )
        }

        esperados = {
            self.lote.pk: Decimal('80.000'),
            lote_adicional.pk: Decimal('15.000')
        }

        self.assertEqual(
            consumos_originales,
            esperados
        )

        self.assertEqual(
            consumos_adicionales,
            esperados
        )

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        self.verificar_entrega_integracion(pedido)

        self.assertEqual(
            pedido.total,
            Decimal('50.00')
        )

        self.assertEqual(
            VentaCaja.objects.filter(
                pedido=pedido
            ).values().get(),
            venta_antes
        )

        self.assertEqual(
            list(
                TurnoCaja.objects.order_by('pk').values()
            ),
            turnos_antes
        )

        self.assertEqual(
            self.obtener_reserva_original_repeticion(reserva),
            reserva_antes
        )

        self.lote.refresh_from_db()
        lote_adicional.refresh_from_db()

        self.assertEqual(
            self.lote.existencia,
            Decimal('40.000')
        )

        self.assertEqual(
            lote_adicional.existencia,
            Decimal('70.000')
        )

        disponibilidad = consultar_disponibilidad_ingrediente(
            ingrediente_adicional.pk
        )

        self.assertEqual(
            disponibilidad['existencia_reservada'],
            self.CERO
        )

        self.assertEqual(
            disponibilidad['existencia_disponible'],
            Decimal('70.000')
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                tipo=MovimientoInventario.Tipo.CONSUMO
            ).count(),
            4
        )

        self.assertEqual(
            Preparacion.objects.filter(
                detalle__pedido=pedido
            ).count(),
            1
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-169: OK. Integracion completa de cocina, inventario, caja y entrega.')


    # =================================================
    # D.6.4.5: ENDPOINTS DE OPERACIONES
    # =================================================

    def cliente_operaciones_prueba(self, usuario=None):

        cliente = APIClient()

        if usuario is not None:

            cliente.force_authenticate(user=usuario)

        return cliente

    def verificar_http_operacion(self, respuesta, esperado):

        self.assertEqual(
            respuesta.status_code,
            esperado,
            respuesta.content.decode()
        )

        return respuesta.json()

    def datos_incidencia_api_prueba(self, tipo='derrame'):

        return {
            'clave_operacion': str(uuid4()),
            'tipo': tipo,
            'descripcion': 'Incidencia detectada durante la preparación.'
        }

    # =================================================
    # D6-170: CANCELACION TOTAL MEDIANTE API
    # =================================================

    def test_D6_170_api_cancelacion_total(self):

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        colaborador = self.cliente_operaciones_prueba(pedido.cajero)
        admin = self.cliente_operaciones_prueba(self.administrador)

        url = f'/api/pedidos/{pedido.pk}/cancelaciones/'

        datos = {
            'tipo': 'total',
            'motivo': 'Cancelación solicitada por el cliente.'
        }

        respuesta = colaborador.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 201)

        solicitud_id = resultado['registro']['id']

        self.assertTrue(resultado['modificada'])

        respuesta = colaborador.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertFalse(resultado['modificada'])

        self.assertEqual(resultado['registro']['id'], solicitud_id)

        self.verificar_inventario(
            fisica=100,
            reservada=80,
            disponible=20
        )

        url = f'/api/pedidos/cancelaciones/{solicitud_id}/resolver/'

        datos = {
            'aprobar': True,
            'motivo_resolucion': 'Cancelación autorizada.',
            'destinos': {}
        }

        respuesta = admin.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertTrue(resultado['modificada'])

        solicitud = SolicitudCancelacionPedido.objects.get(
            pk=solicitud_id
        )

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        estado_antes = self.obtener_estado_repeticiones()

        respuesta = admin.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertFalse(resultado['modificada'])

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_inventario(
            fisica=100,
            reservada=0,
            disponible=100
        )

        print('\nD6-170: OK. Cancelacion total mediante API.')

    # =================================================
    # D6-171: CANCELACION PARCIAL
    # =================================================

    def test_D6_171_api_cancelacion_parcial(self):

        pedido, reserva, preparaciones = (
            self.preparar_cancelacion_parcial(cantidad=2)
        )

        primera, segunda = preparaciones

        colaborador = self.cliente_operaciones_prueba(pedido.cajero)
        admin = self.cliente_operaciones_prueba(self.administrador)

        url = f'/api/pedidos/{pedido.pk}/cancelaciones/'

        datos = {
            'tipo': 'parcial',
            'motivo': 'Cancelar una unidad.',
            'preparaciones': [primera.pk]
        }

        respuesta = colaborador.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 201)

        solicitud_id = resultado['registro']['id']

        resolver_url = (
            f'/api/pedidos/cancelaciones/{solicitud_id}/resolver/'
        )

        respuesta = admin.post(
            resolver_url,
            {
                'aprobar': False,
                'motivo_resolucion': 'Solicitud rechazada.'
            },
            format='json'
        )

        self.verificar_http_operacion(respuesta, 200)

        primera.refresh_from_db()

        self.assertFalse(primera.cancelada)

        respuesta = colaborador.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 201)

        nueva_id = resultado['registro']['id']

        self.assertNotEqual(nueva_id, solicitud_id)

        respuesta = admin.post(
            f'/api/pedidos/cancelaciones/{nueva_id}/resolver/',
            {
                'aprobar': True,
                'motivo_resolucion': 'Cancelación parcial autorizada.'
            },
            format='json'
        )

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertEqual(
            resultado['registro']['tipo'],
            'parcial'
        )

        primera.refresh_from_db()
        segunda.refresh_from_db()
        pedido.refresh_from_db()

        self.assertTrue(primera.cancelada)
        self.assertFalse(segunda.cancelada)

        self.assertEqual(
            pedido.total,
            Decimal('100.00')
        )

        self.verificar_inventario(
            fisica=100,
            reservada=30,
            disponible=70
        )

        print('\nD6-171: OK. Cancelacion parcial y rechazo mediante API.')

    # =================================================
    # D6-172: PERMISOS DE CANCELACIONES
    # =================================================

    def test_D6_172_api_permisos_cancelacion(self):

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        otro = get_user_model().objects.create_user(
            username='otro_colaborador_operaciones',
            password='PruebaTemporal123!'
        )

        otro.groups.add(
            Group.objects.get(name='colaborador')
        )

        cocinero = self.crear_cocinero_prueba()

        propietario = self.cliente_operaciones_prueba(pedido.cajero)
        ajeno = self.cliente_operaciones_prueba(otro)
        cocina = self.cliente_operaciones_prueba(cocinero)
        admin = self.cliente_operaciones_prueba(self.administrador)

        url = f'/api/pedidos/{pedido.pk}/cancelaciones/'

        datos = {
            'tipo': 'total',
            'motivo': 'Cancelar pedido.'
        }

        estado_antes = self.obtener_estado_repeticiones()

        self.verificar_http_operacion(
            ajeno.post(url, datos, format='json'),
            404
        )

        self.verificar_http_operacion(
            cocina.post(url, datos, format='json'),
            403
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        respuesta = propietario.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 201)

        solicitud_id = resultado['registro']['id']

        consulta = '/api/pedidos/cancelaciones/'

        for cliente, cantidad in (
            (propietario, 1),
            (admin, 1),
            (ajeno, 0)
        ):

            respuesta = cliente.get(
                consulta,
                {'pedido': pedido.pk}
            )

            resultado = self.verificar_http_operacion(
                respuesta,
                200
            )

            self.assertEqual(resultado['count'], cantidad)

        respuesta = propietario.post(
            f'/api/pedidos/cancelaciones/{solicitud_id}/resolver/',
            {
                'aprobar': True,
                'motivo_resolucion': 'Resolución no autorizada.'
            },
            format='json'
        )

        self.verificar_http_operacion(respuesta, 403)

        self.verificar_http_operacion(
            cocina.get(consulta),
            403
        )

        self.verificar_http_operacion(
            admin.get(consulta, {'estado': 'invalido'}),
            400
        )

        print('\nD6-172: OK. Permisos y consultas de cancelaciones.')

    # =================================================
    # D6-173: REASIGNACION MEDIANTE API
    # =================================================

    def test_D6_173_api_reasignacion(self):

        (
            pedido, reserva, preparaciones,
            origen, lote_destino
        ) = self.preparar_reasignacion_real()

        admin = self.cliente_operaciones_prueba(self.administrador)

        url = f'/api/pedidos/{pedido.pk}/reasignaciones/'

        datos = {
            'clave_operacion': str(uuid4()),
            'motivo': 'Sustituir mercancía reservada vencida.'
        }

        respuesta = admin.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 201)

        operacion_id = resultado['registro']['id']

        self.assertTrue(resultado['modificada'])

        self.assertEqual(
            len(resultado['registro']['detalles']),
            1
        )

        self.assertEqual(
            resultado['registro']['detalles'][0]['lote_destino'],
            lote_destino.pk
        )

        estado_antes = self.obtener_estado_repeticiones()

        respuesta = admin.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertFalse(resultado['modificada'])

        self.assertEqual(resultado['registro']['id'], operacion_id)

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        respuesta = admin.get(
            '/api/inventario/reasignaciones/',
            {'pedido': pedido.pk}
        )

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertEqual(resultado['count'], 1)

        self.verificar_disponibilidad_reasignacion(
            fisica=200,
            reservada=80,
            disponible=20
        )

        print('\nD6-173: OK. Reasignacion e idempotencia mediante API.')

    # =================================================
    # D6-174: VALIDACIONES DE REASIGNACION
    # =================================================

    def test_D6_174_api_validaciones_reasignacion(self):

        pedido, reserva, preparaciones = (
            self.preparar_pedido_cocina()
        )

        admin = self.cliente_operaciones_prueba(self.administrador)
        colaborador = self.cliente_operaciones_prueba(pedido.cajero)

        url = f'/api/pedidos/{pedido.pk}/reasignaciones/'

        datos = {
            'clave_operacion': str(uuid4()),
            'motivo': 'Reasignación de prueba.'
        }

        estado_antes = self.obtener_estado_repeticiones()

        self.verificar_http_operacion(
            colaborador.post(url, datos, format='json'),
            403
        )

        self.verificar_http_operacion(
            admin.post(
                url,
                {
                    'clave_operacion': 'uuid-invalido',
                    'motivo': 'Reasignación inválida.'
                },
                format='json'
            ),
            400
        )

        self.verificar_http_operacion(
            admin.get(
                '/api/inventario/reasignaciones/',
                {'estado': 'pendiente'}
            ),
            400
        )

        # No hay lotes vencidos que requieran reasignacion.

        self.verificar_http_operacion(
            admin.post(url, datos, format='json'),
            409
        )

        self.verificar_http_operacion(
            colaborador.get('/api/inventario/reasignaciones/'),
            403
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        print('\nD6-174: OK. Reasignaciones invalidas protegidas.')

    # =================================================
    # D6-175: REPORTE ORIGINAL DE INCIDENCIA
    # =================================================

    def test_D6_175_api_reportar_incidencia(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        cliente = self.cliente_operaciones_prueba(cocinero)

        url = (
            f'/api/cocina/preparaciones/{preparacion.pk}/incidencias/'
        )

        datos = self.datos_incidencia_api_prueba()

        respuesta = cliente.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 201)

        incidencia_id = resultado['registro']['id']

        self.assertIsNone(
            resultado['registro']['repeticion_afectada']
        )

        estado_antes = self.obtener_estado_repeticiones()

        respuesta = cliente.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertFalse(resultado['modificada'])

        self.assertEqual(resultado['registro']['id'], incidencia_id)

        respuesta = cliente.post(
            url,
            {
                **datos,
                'descripcion': 'Descripción diferente.'
            },
            format='json'
        )

        self.verificar_http_operacion(respuesta, 409)

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        respuesta = cliente.get(
            '/api/cocina/incidencias/',
            {
                'pedido': pedido.pk,
                'estado': 'pendiente'
            }
        )

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertEqual(resultado['count'], 1)

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-175: OK. Reporte e idempotencia de incidencia.')

    # =================================================
    # D6-176: RESOLUCION PARA CONTINUAR
    # =================================================

    def test_D6_176_api_continuar_incidencia(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        cocina = self.cliente_operaciones_prueba(cocinero)
        admin = self.cliente_operaciones_prueba(self.administrador)

        respuesta = cocina.post(
            f'/api/cocina/preparaciones/{preparacion.pk}/incidencias/',
            self.datos_incidencia_api_prueba(tipo='equipo'),
            format='json'
        )

        resultado = self.verificar_http_operacion(respuesta, 201)

        incidencia_id = resultado['registro']['id']

        url = f'/api/cocina/incidencias/{incidencia_id}/resolver/'

        datos = {
            'resolucion': 'continuar',
            'motivo_resolucion': 'Producto revisado y apto.',
            'producto_apto': True
        }

        self.verificar_http_operacion(
            cocina.post(url, datos, format='json'),
            403
        )

        self.verificar_http_operacion(
            admin.post(
                url,
                {**datos, 'producto_apto': 'true'},
                format='json'
            ),
            400
        )

        self.verificar_http_operacion(
            admin.post(
                url,
                {**datos, 'producto_apto': False},
                format='json'
            ),
            400
        )

        respuesta = admin.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertEqual(
            resultado['registro']['resolucion'],
            'continuar'
        )

        self.assertIsNone(resultado['repeticion'])

        estado_antes = self.obtener_estado_repeticiones()

        respuesta = admin.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertFalse(resultado['modificada'])

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        self.verificar_accion_cocina_ok(
            preparacion,
            'finalizar',
            cocinero
        )

        self.verificar_entrega_integracion(pedido)

        self.verificar_inventario(
            fisica=20,
            reservada=0,
            disponible=20
        )

        print('\nD6-176: OK. Continuacion autorizada mediante API.')

    # =================================================
    # D6-177: CICLO COMPLETO DE REPETICION
    # =================================================

    def test_D6_177_api_ciclo_repeticion(self):

        pedido, reserva, preparacion, cocinero = (
            self.preparar_incidencia_prueba()
        )

        cocina = self.cliente_operaciones_prueba(cocinero)
        admin = self.cliente_operaciones_prueba(self.administrador)

        respuesta = cocina.post(
            f'/api/cocina/preparaciones/{preparacion.pk}/incidencias/',
            self.datos_incidencia_api_prueba(),
            format='json'
        )

        resultado = self.verificar_http_operacion(respuesta, 201)

        incidencia_id = resultado['registro']['id']

        url = f'/api/cocina/incidencias/{incidencia_id}/resolver/'

        datos = {
            'resolucion': 'repetir',
            'motivo_resolucion': 'Se autoriza repetir el producto.',
            'destino_producto': 'Producto original descartado.'
        }

        respuesta = admin.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        repeticion_id = resultado['repeticion']['id']

        self.assertEqual(
            resultado['repeticion']['estado'],
            'autorizada'
        )

        respuesta = admin.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertFalse(resultado['modificada'])

        self.assertEqual(
            resultado['repeticion']['id'],
            repeticion_id
        )

        url = f'/api/cocina/repeticiones/{repeticion_id}/'

        # No existe suficiente inventario para repetir.

        self.verificar_http_operacion(
            cocina.patch(url, {'accion': 'iniciar'}, format='json'),
            409
        )

        self.abastecer_lote_repeticion_prueba(100)

        for accion in ('iniciar', 'finalizar'):

            respuesta = cocina.patch(
                url,
                {'accion': accion},
                format='json'
            )

            resultado = self.verificar_http_operacion(
                respuesta,
                200
            )

            self.assertTrue(resultado['modificada'])

            estado_antes = self.obtener_estado_repeticiones()

            respuesta = cocina.patch(
                url,
                {'accion': accion},
                format='json'
            )

            resultado = self.verificar_http_operacion(
                respuesta,
                200
            )

            self.assertFalse(resultado['modificada'])

            self.assertEqual(
                self.obtener_estado_repeticiones(),
                estado_antes
            )

        self.assertEqual(
            resultado['registro']['estado'],
            'lista'
        )

        self.assertEqual(
            MovimientoInventario.objects.filter(
                repeticion_id=repeticion_id
            ).count(),
            1
        )

        self.verificar_entrega_integracion(pedido)

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-177: OK. Ciclo completo de repeticion mediante API.')

    # =================================================
    # D6-178: INCIDENCIAS SUCESIVAS
    # =================================================

    def test_D6_178_api_incidencias_sucesivas(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original, primera
        ) = self.preparar_repeticion_iniciada_prueba()

        cocina = self.cliente_operaciones_prueba(cocinero)
        admin = self.cliente_operaciones_prueba(self.administrador)

        url = f'/api/cocina/repeticiones/{primera.pk}/incidencias/'

        datos = self.datos_incidencia_api_prueba()

        respuesta = cocina.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 201)

        incidencia_id = resultado['registro']['id']

        self.assertEqual(
            resultado['registro']['repeticion_afectada'],
            primera.pk
        )

        respuesta = cocina.post(url, datos, format='json')

        resultado = self.verificar_http_operacion(respuesta, 200)

        self.assertFalse(resultado['modificada'])

        respuesta = admin.post(
            f'/api/cocina/incidencias/{incidencia_id}/resolver/',
            {
                'resolucion': 'repetir',
                'motivo_resolucion': 'Se autoriza un nuevo intento.',
                'destino_producto': 'Intento adicional descartado.'
            },
            format='json'
        )

        resultado = self.verificar_http_operacion(respuesta, 200)

        segunda_id = resultado['repeticion']['id']

        primera.refresh_from_db()

        self.assertEqual(
            primera.estado,
            RepeticionPreparacion.Estado.CANCELADA
        )

        self.verificar_http_operacion(
            cocina.patch(
                f'/api/cocina/repeticiones/{primera.pk}/',
                {'accion': 'finalizar'},
                format='json'
            ),
            409
        )

        self.abastecer_lote_repeticion_prueba(100)

        for accion in ('iniciar', 'finalizar'):

            respuesta = cocina.patch(
                f'/api/cocina/repeticiones/{segunda_id}/',
                {'accion': accion},
                format='json'
            )

            self.verificar_http_operacion(respuesta, 200)

        self.verificar_entrega_integracion(pedido)

        self.verificar_inventario(
            fisica=60,
            reservada=0,
            disponible=60
        )

        print('\nD6-178: OK. Incidencias sucesivas mediante API.')

    # =================================================
    # D6-179: CANCELAR REPETICION CON INCIDENCIA
    # =================================================

    def test_D6_179_api_cancelar_repeticion(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia_original, repeticion
        ) = self.preparar_repeticion_iniciada_prueba()

        cocina = self.cliente_operaciones_prueba(cocinero)
        admin = self.cliente_operaciones_prueba(self.administrador)
        colaborador = self.cliente_operaciones_prueba(pedido.cajero)

        respuesta = cocina.post(
            f'/api/cocina/repeticiones/{repeticion.pk}/incidencias/',
            self.datos_incidencia_api_prueba(),
            format='json'
        )

        resultado = self.verificar_http_operacion(respuesta, 201)

        incidencia_id = resultado['registro']['id']

        movimientos_antes = (
            self.obtener_consumos_historicos_prueba()
        )

        respuesta = colaborador.post(
            f'/api/pedidos/{pedido.pk}/cancelaciones/',
            {
                'tipo': 'total',
                'motivo': 'El cliente solicita cancelar su pedido.'
            },
            format='json'
        )

        resultado = self.verificar_http_operacion(respuesta, 201)

        solicitud_id = resultado['registro']['id']

        url = f'/api/pedidos/cancelaciones/{solicitud_id}/resolver/'

        datos = {
            'aprobar': True,
            'motivo_resolucion': 'Cancelación autorizada.',
            'destinos': {
                str(preparacion.pk): 'Producto repetido descartado.'
            }
        }

        self.verificar_http_operacion(
            admin.post(
                url,
                {**datos, 'destinos': {}},
                format='json'
            ),
            409
        )

        respuesta = admin.post(url, datos, format='json')

        self.verificar_http_operacion(respuesta, 200)

        incidencia = IncidenciaPreparacion.objects.get(
            pk=incidencia_id
        )

        solicitud = SolicitudCancelacionPedido.objects.get(
            pk=solicitud_id
        )

        self.assertEqual(
            incidencia.resolucion,
            IncidenciaPreparacion.Resolucion.CANCELAR
        )

        self.verificar_cancelacion_cerrada(
            pedido,
            reserva,
            solicitud
        )

        self.verificar_repeticion_cancelada_prueba(
            repeticion,
            iniciada=True
        )

        self.assertEqual(
            self.obtener_consumos_historicos_prueba(),
            movimientos_antes
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-179: OK. Cancelacion de repeticion mediante API.')

    # =================================================
    # D6-180: PERMISOS DE INCIDENCIAS Y REPETICIONES
    # =================================================

    def test_D6_180_api_permisos_cocina(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real()

        otro = self.crear_cocinero_prueba(
            nombre='cocinero_ajeno_operaciones'
        )

        propietario = self.cliente_operaciones_prueba(cocinero)
        ajeno = self.cliente_operaciones_prueba(otro)
        admin = self.cliente_operaciones_prueba(self.administrador)
        colaborador = self.cliente_operaciones_prueba(pedido.cajero)
        anonimo = self.cliente_operaciones_prueba()

        for url in (
            '/api/cocina/incidencias/',
            '/api/cocina/repeticiones/'
        ):

            for cliente, cantidad in (
                (propietario, 1),
                (ajeno, 0),
                (admin, 1)
            ):

                respuesta = cliente.get(
                    url,
                    {'pedido': pedido.pk}
                )

                resultado = self.verificar_http_operacion(
                    respuesta,
                    200
                )

                self.assertEqual(resultado['count'], cantidad)

            self.verificar_http_operacion(
                colaborador.get(url),
                403
            )

            self.assertIn(
                anonimo.get(url).status_code,
                (401, 403)
            )

        estado_antes = self.obtener_estado_repeticiones()

        url = f'/api/cocina/repeticiones/{repeticion.pk}/'

        self.verificar_http_operacion(
            ajeno.patch(
                url,
                {'accion': 'iniciar'},
                format='json'
            ),
            404
        )

        self.verificar_http_operacion(
            colaborador.patch(
                url,
                {'accion': 'iniciar'},
                format='json'
            ),
            403
        )

        self.verificar_http_operacion(
            ajeno.post(
                f'/api/cocina/preparaciones/{preparacion.pk}/incidencias/',
                self.datos_incidencia_api_prueba(),
                format='json'
            ),
            404
        )

        self.verificar_http_operacion(
            ajeno.post(
                f'/api/cocina/repeticiones/{repeticion.pk}/incidencias/',
                self.datos_incidencia_api_prueba(),
                format='json'
            ),
            404
        )

        self.assertEqual(
            self.obtener_estado_repeticiones(),
            estado_antes
        )

        print('\nD6-180: OK. Registros de cocina ajenos protegidos.')

    # =================================================
    # D6-181: SERIALIZACION DEL ESTADO OPERATIVO
    # =================================================

    def test_D6_181_serializacion_operativa(self):

        (
            pedido, reserva, preparacion,
            cocinero, incidencia, repeticion
        ) = self.preparar_repeticion_real(
            finalizar_original=True
        )

        preparacion.refresh_from_db()

        datos = PreparacionSerializer(preparacion).data

        self.assertEqual(
            datos['estado'],
            'listo'
        )

        self.assertEqual(
            datos['operacion']['estado_operativo'],
            'preparacion'
        )

        self.assertTrue(
            datos['operacion']['bloqueada_original']
        )

        self.assertFalse(
            datos['operacion']['historial_inconsistente']
        )

        self.assertEqual(
            datos['operacion']['repeticion_vigente']['id'],
            repeticion.pk
        )

        self.assertEqual(
            datos['operacion']['repeticion_vigente']['estado'],
            'autorizada'
        )

        self.abastecer_lote_repeticion_prueba(100)

        repeticion, iniciada = iniciar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(iniciada)

        repeticion, modificada = finalizar_repeticion(
            repeticion.pk,
            cocinero
        )

        self.assertTrue(modificada)

        pedido.refresh_from_db()

        datos = PedidoCocinaSerializer(pedido).data

        unidad = datos['detalles'][0]['preparaciones'][0]

        self.assertEqual(
            unidad['operacion']['estado_operativo'],
            'listo'
        )

        self.assertEqual(
            unidad['operacion']['repeticion_vigente']['estado'],
            'lista'
        )

        self.verificar_entrega_integracion(pedido)

        preparacion.refresh_from_db()

        datos = PreparacionSerializer(preparacion).data

        self.assertTrue(
            datos['operacion']['bloqueada']
        )

        self.verificar_inventario(
            fisica=40,
            reservada=0,
            disponible=40
        )

        print('\nD6-181: OK. Estado operativo disponible para Angular.')