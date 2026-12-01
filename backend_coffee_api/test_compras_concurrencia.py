from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4
from django.contrib.auth import get_user_model
from django.db import connection, connections, close_old_connections
from django.test import TransactionTestCase
from django.utils import timezone
from backend_coffee_api.models import Ingrediente, Proveedor, OrdenCompra, RecepcionMercancia, DetalleRecepcion, LoteInventario, MovimientoInventario
from backend_coffee_api.services.compras import crear_orden, enviar_orden, confirmar_orden, registrar_recepcion, ErrorCompra


class ComprasConcurrenciaTests(TransactionTestCase):

    def setUp(self):

        self.assertEqual(connection.vendor, 'mysql')

        self.assertTrue(
            connection.features.has_select_for_update
        )

        self.usuario = get_user_model().objects.create_user(
            username='admin_pruebas_compras'
        )

        self.proveedor = Proveedor.objects.create(
            nombre='Proveedor concurrencia',
            activo=True
        )

        self.ingrediente = Ingrediente.objects.create(
            nombre='Cafe concurrencia',
            unidad='g',
            activo=True
        )

        self.orden = crear_orden(
            usuario=self.usuario,
            proveedor_id=self.proveedor.pk,
            detalles=[
                {
                    'ingrediente': self.ingrediente.pk,
                    'cantidad': Decimal('5.000'),
                    'unidad': 'kg',
                    'costo_unitario': Decimal('250.000000')
                }
            ]
        )

        enviar_orden(
            self.usuario,
            self.orden.pk
        )

        confirmar_orden(
            self.usuario,
            self.orden.pk
        )

        self.detalle = self.orden.detalles.get()


    # =================================================
    # FUNCIONES AUXILIARES
    # =================================================

    def construir_recepcion(
        self,
        clave,
        codigo,
        cantidad,
        directa=False
    ):

        return {
            'proveedor_id': self.proveedor.pk,
            'orden_id': (
                None
                if directa
                else self.orden.pk
            ),
            'clave_operacion': clave,
            'fecha_recepcion': timezone.localdate(),
            'referencia': 'PRUEBA-CONCURRENCIA',
            'detalles': [
                {
                    'detalle_orden': (
                        None
                        if directa
                        else self.detalle.pk
                    ),
                    'ingrediente': self.ingrediente.pk,
                    'codigo_lote': codigo,
                    'cantidad': Decimal(str(cantidad)),
                    'unidad': 'kg',
                    'costo_unitario': Decimal('250.000000')
                }
            ]
        }


    def ejecutar_simultaneamente(self, datos_a, datos_b):

        barrera = Barrier(2)

        usuario_id = self.usuario.pk

        def ejecutar(datos):

            close_old_connections()

            try:

                usuario = get_user_model().objects.get(
                    pk=usuario_id
                )

                # Las dos solicitudes comenzarán juntas.

                barrera.wait(timeout=15)

                recepcion, creada = registrar_recepcion(
                    usuario=usuario,
                    **datos
                )

                return (
                    'creada' if creada else 'recuperada',
                    recepcion.pk
                )

            except ErrorCompra as error:

                return (
                    'rechazada',
                    str(error)
                )

            finally:

                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:

            solicitud_a = executor.submit(
                ejecutar,
                datos_a
            )

            solicitud_b = executor.submit(
                ejecutar,
                datos_b
            )

            return [
                solicitud_a.result(timeout=90),
                solicitud_b.result(timeout=90)
            ]


    def verificar_inventario(self, cantidad):

        self.assertEqual(
            RecepcionMercancia.objects.count(),
            1
        )

        self.assertEqual(
            DetalleRecepcion.objects.count(),
            1
        )

        self.assertEqual(
            LoteInventario.objects.count(),
            1
        )

        self.assertEqual(
            MovimientoInventario.objects.count(),
            1
        )

        lote = LoteInventario.objects.get()

        movimiento = MovimientoInventario.objects.get()

        self.assertEqual(
            lote.existencia,
            Decimal(str(cantidad))
        )

        self.assertEqual(
            movimiento.cantidad,
            Decimal(str(cantidad))
        )

        self.assertEqual(
            movimiento.existencia_posterior,
            lote.existencia
        )

        self.assertEqual(
            movimiento.tipo,
            MovimientoInventario.Tipo.ENTRADA
        )


    # =================================================
    # D4-74: UUID IDÉNTICO SIMULTÁNEO
    # =================================================

    def test_d4_74_uuid_identico_simultaneo(self):

        clave = uuid4()

        datos_a = self.construir_recepcion(
            clave,
            'CONC-CAF-001',
            '5'
        )

        datos_b = self.construir_recepcion(
            clave,
            'CONC-CAF-001',
            '5'
        )

        resultados = self.ejecutar_simultaneamente(
            datos_a,
            datos_b
        )

        self.assertCountEqual(
            [resultado[0] for resultado in resultados],
            ['creada', 'recuperada']
        )

        self.assertEqual(
            resultados[0][1],
            resultados[1][1]
        )

        self.verificar_inventario('5000.000')

        self.orden.refresh_from_db()

        self.assertEqual(
            self.orden.estado,
            OrdenCompra.Estado.RECIBIDA
        )

        self.assertEqual(
            self.detalle.cantidad_pendiente,
            Decimal('0.000')
        )

        print('\\nD4-74: OK')
        print('Una recepcion y un reintento sin duplicacion.')


    # =================================================
    # D4-75: RECEPCIONES SIMULTÁNEAS EXCEDIDAS
    # =================================================

    def test_d4_75_recepciones_simultaneas_excedidas(self):

        datos_a = self.construir_recepcion(
            uuid4(),
            'CONC-EXCESO-A',
            '3'
        )

        datos_b = self.construir_recepcion(
            uuid4(),
            'CONC-EXCESO-B',
            '3'
        )

        resultados = self.ejecutar_simultaneamente(
            datos_a,
            datos_b
        )

        self.assertCountEqual(
            [resultado[0] for resultado in resultados],
            ['creada', 'rechazada']
        )

        rechazo = next(
            resultado[1]
            for resultado in resultados
            if resultado[0] == 'rechazada'
        )

        self.assertIn(
            'supera',
            rechazo.casefold()
        )

        self.verificar_inventario('3000.000')

        self.orden.refresh_from_db()

        self.assertEqual(
            self.orden.estado,
            OrdenCompra.Estado.PARCIALMENTE_RECIBIDA
        )

        self.assertEqual(
            self.detalle.cantidad_recibida,
            Decimal('3000.000')
        )

        self.assertEqual(
            self.detalle.cantidad_pendiente,
            Decimal('2000.000')
        )

        print('\\nD4-75: OK')
        print('Una recepcion aceptada y otra rechazada.')


    # =================================================
    # D4-76: UUID SIMULTÁNEO CON DATOS DISTINTOS
    # =================================================

    def test_d4_76_uuid_simultaneo_datos_distintos(self):

        clave = uuid4()

        datos_a = self.construir_recepcion(
            clave,
            'CONC-DIRECTA-001',
            '1',
            directa=True
        )

        datos_b = self.construir_recepcion(
            clave,
            'CONC-DIRECTA-001',
            '2',
            directa=True
        )

        resultados = self.ejecutar_simultaneamente(
            datos_a,
            datos_b
        )

        self.assertCountEqual(
            [resultado[0] for resultado in resultados],
            ['creada', 'rechazada']
        )

        rechazo = next(
            resultado[1]
            for resultado in resultados
            if resultado[0] == 'rechazada'
        )

        self.assertIn(
            'datos diferentes',
            rechazo.casefold()
        )

        detalle = DetalleRecepcion.objects.get()

        self.assertIn(
            detalle.cantidad_normalizada,
            [
                Decimal('1000.000'),
                Decimal('2000.000')
            ]
        )

        self.verificar_inventario(
            detalle.cantidad_normalizada
        )

        self.assertTrue(
            detalle.recepcion.es_compra_directa
        )

        self.orden.refresh_from_db()

        self.assertEqual(
            self.orden.estado,
            OrdenCompra.Estado.PENDIENTE_RECEPCION
        )

        self.assertEqual(
            self.detalle.cantidad_recibida,
            Decimal('0.000')
        )

        print('\\nD4-76: OK')
        print('UUID duplicado con datos distintos rechazado.')