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
from backend_coffee_api.serializers import PedidoSerializer, PedidoCocinaSerializer, PedidoEntregaSerializer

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
                + asignacion.cantidad_liberada,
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