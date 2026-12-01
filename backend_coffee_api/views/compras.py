from django.db import transaction, IntegrityError
from django.db.models import Q, Prefetch
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination
from backend_coffee_api.permissions import EsAdministrador
from backend_coffee_api.models import Proveedor, OrdenCompra, DetalleOrdenCompra, RecepcionMercancia, DetalleRecepcion
from backend_coffee_api.serializers import ProveedorSerializer, CrearOrdenCompraSerializer, EditarOrdenCompraSerializer, CancelarOrdenCompraSerializer, OrdenCompraSerializer, RegistrarRecepcionSerializer, RecepcionMercanciaSerializer, FiltroProveedoresSerializer, FiltroOrdenesCompraSerializer, FiltroRecepcionesSerializer
from backend_coffee_api.services.compras import crear_orden, editar_orden, enviar_orden, confirmar_orden, cancelar_orden, registrar_recepcion, ErrorCompra


# =====================================================
# PAGINACIÓN DE COMPRAS
# =====================================================

class ComprasPagination(PageNumberPagination):

    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100


def respuesta_paginada(request, queryset, serializer_class, vista):

    paginador = ComprasPagination()

    pagina = paginador.paginate_queryset(
        queryset,
        request,
        view=vista
    )

    serializer = serializer_class(
        pagina,
        many=True
    )

    return paginador.get_paginated_response(
        serializer.data
    )


# =====================================================
# FUNCIONES AUXILIARES
# =====================================================

def consultar_ordenes():

    return OrdenCompra.objects.select_related(
        'proveedor',
        'usuario',
        'enviado_por',
        'cancelado_por'
    ).prefetch_related(
        Prefetch(
            'detalles',
            queryset=DetalleOrdenCompra.objects.select_related(
                'ingrediente'
            ).order_by('id')
        )
    ).order_by(
        '-creation',
        '-id'
    )


def consultar_recepciones():

    return RecepcionMercancia.objects.select_related(
        'proveedor',
        'orden',
        'usuario'
    ).prefetch_related(
        Prefetch(
            'detalles',
            queryset=DetalleRecepcion.objects.select_related(
                'ingrediente',
                'detalle_orden',
                'movimiento__lote'
            ).order_by('id')
        )
    ).order_by(
        '-creation',
        '-id'
    )


def aplicar_filtro_fechas(queryset, filtros, campo):

    if 'fecha_desde' in filtros:

        queryset = queryset.filter(
            **{
                f'{campo}__gte': filtros['fecha_desde']
            }
        )

    if 'fecha_hasta' in filtros:

        queryset = queryset.filter(
            **{
                f'{campo}__lte': filtros['fecha_hasta']
            }
        )

    return queryset


def respuesta_error_compra(error):

    return Response(
        {
            'message': str(error)
        },
        status=status.HTTP_400_BAD_REQUEST
    )


def respuesta_conflicto():

    return Response(
        {
            'message': (
                'Ocurrió un conflicto de integridad. '
                'Verifica los datos de la operación.'
            )
        },
        status=status.HTTP_409_CONFLICT
    )


# =====================================================
# PROVEEDORES - LISTADO Y CREACIÓN
# =====================================================

class ProveedoresView(APIView):

    permission_classes = [EsAdministrador]

    def get(self, request):

        serializer = FiltroProveedoresSerializer(
            data=dict(request.query_params.items())
        )

        serializer.is_valid(raise_exception=True)

        filtros = serializer.validated_data

        proveedores = Proveedor.objects.all()

        if 'activo' in filtros:

            proveedores = proveedores.filter(
                activo=filtros['activo']
            )

        buscar = filtros.get('buscar', '').strip()

        if buscar:

            proveedores = proveedores.filter(
                Q(nombre__icontains=buscar)
                | Q(contacto__icontains=buscar)
                | Q(rfc__icontains=buscar)
                | Q(telefono__icontains=buscar)
                | Q(correo__icontains=buscar)
            )

        proveedores = proveedores.order_by(
            'nombre',
            'id'
        )

        return respuesta_paginada(
            request,
            proveedores,
            ProveedorSerializer,
            self
        )

    def post(self, request):

        serializer = ProveedorSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        try:

            with transaction.atomic():

                proveedor = serializer.save()

        except IntegrityError:

            return respuesta_conflicto()

        return Response(
            {
                'message': 'Proveedor registrado correctamente.',
                'proveedor': ProveedorSerializer(proveedor).data
            },
            status=status.HTTP_201_CREATED
        )

# =====================================================
# PROVEEDORES - DETALLE Y ACTUALIZACIÓN
# =====================================================

class ProveedorDetalleView(APIView):

    permission_classes = [EsAdministrador]

    def get(self, request, id):

        proveedor = get_object_or_404(
            Proveedor,
            pk=id
        )

        return Response({
            'proveedor': ProveedorSerializer(proveedor).data
        })

    def patch(self, request, id):

        try:

            with transaction.atomic():

                proveedor = get_object_or_404(
                    Proveedor.objects.select_for_update(),
                    pk=id
                )

                serializer = ProveedorSerializer(
                    proveedor,
                    data=request.data,
                    partial=True
                )

                serializer.is_valid(raise_exception=True)

                proveedor = serializer.save()

        except IntegrityError:

            return respuesta_conflicto()

        return Response({
            'message': 'Proveedor actualizado correctamente.',
            'proveedor': ProveedorSerializer(proveedor).data
        })


# =====================================================
# ÓRDENES - LISTADO Y CREACIÓN
# =====================================================

class OrdenesCompraView(APIView):

    permission_classes = [EsAdministrador]

    def get(self, request):

        serializer = FiltroOrdenesCompraSerializer(
            data=request.query_params
        )

        serializer.is_valid(raise_exception=True)

        filtros = serializer.validated_data

        ordenes = consultar_ordenes()

        if 'proveedor' in filtros:

            ordenes = ordenes.filter(
                proveedor_id=filtros['proveedor']
            )

        if 'estado' in filtros:

            ordenes = ordenes.filter(
                estado=filtros['estado']
            )

        ordenes = aplicar_filtro_fechas(
            ordenes,
            filtros,
            'fecha_orden'
        )

        return respuesta_paginada(
            request,
            ordenes,
            OrdenCompraSerializer,
            self
        )

    def post(self, request):

        serializer = CrearOrdenCompraSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        try:

            orden = crear_orden(
                usuario=request.user,
                proveedor_id=datos['proveedor'],
                detalles=datos['detalles'],
                fecha_entrega_estimada=datos[
                    'fecha_entrega_estimada'
                ],
                observaciones=datos['observaciones']
            )

        except ErrorCompra as error:

            return respuesta_error_compra(error)

        except IntegrityError:

            return respuesta_conflicto()

        orden = consultar_ordenes().get(
            pk=orden.pk
        )

        return Response(
            {
                'message': 'Orden de compra creada correctamente.',
                'orden': OrdenCompraSerializer(orden).data
            },
            status=status.HTTP_201_CREATED
        )


# =====================================================
# ÓRDENES - DETALLE Y EDICIÓN
# =====================================================

class OrdenCompraDetalleView(APIView):

    permission_classes = [EsAdministrador]

    def get(self, request, id):

        orden = get_object_or_404(
            consultar_ordenes(),
            pk=id
        )

        return Response({
            'orden': OrdenCompraSerializer(orden).data
        })

    def put(self, request, id):

        get_object_or_404(
            OrdenCompra,
            pk=id
        )

        serializer = EditarOrdenCompraSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        try:

            orden = editar_orden(
                usuario=request.user,
                orden_id=id,
                detalles=datos['detalles'],
                fecha_entrega_estimada=datos[
                    'fecha_entrega_estimada'
                ],
                observaciones=datos['observaciones']
            )

        except ErrorCompra as error:

            return respuesta_error_compra(error)

        except IntegrityError:

            return respuesta_conflicto()

        orden = consultar_ordenes().get(
            pk=orden.pk
        )

        return Response({
            'message': 'Orden actualizada correctamente.',
            'orden': OrdenCompraSerializer(orden).data
        })


# =====================================================
# ÓRDENES - TRANSICIONES DE ESTADO
# =====================================================

class OrdenCompraAccionView(APIView):

    permission_classes = [EsAdministrador]

    def post(self, request, id, accion):

        get_object_or_404(
            OrdenCompra,
            pk=id
        )

        try:

            if accion == 'enviar':

                orden = enviar_orden(
                    usuario=request.user,
                    orden_id=id
                )

                mensaje = 'Orden marcada como enviada.'

            elif accion == 'confirmar':

                orden = confirmar_orden(
                    usuario=request.user,
                    orden_id=id
                )

                mensaje = 'Orden habilitada para recibir mercancía.'

            elif accion == 'cancelar':

                serializer = CancelarOrdenCompraSerializer(
                    data=request.data
                )

                serializer.is_valid(
                    raise_exception=True
                )

                orden = cancelar_orden(
                    usuario=request.user,
                    orden_id=id,
                    motivo=serializer.validated_data['motivo']
                )

                mensaje = 'Orden cancelada correctamente.'

            else:

                return Response(
                    {
                        'message': 'La acción no existe.'
                    },
                    status=status.HTTP_404_NOT_FOUND
                )

        except ErrorCompra as error:

            return respuesta_error_compra(error)

        except IntegrityError:

            return respuesta_conflicto()

        orden = consultar_ordenes().get(
            pk=orden.pk
        )

        return Response({
            'message': mensaje,
            'orden': OrdenCompraSerializer(orden).data
        })


# =====================================================
# RECEPCIONES - LISTADO Y REGISTRO
# =====================================================

class RecepcionesMercanciaView(APIView):

    permission_classes = [EsAdministrador]

    def get(self, request):

        serializer = FiltroRecepcionesSerializer(
            data=request.query_params
        )

        serializer.is_valid(raise_exception=True)

        filtros = serializer.validated_data

        recepciones = consultar_recepciones()

        if 'proveedor' in filtros:

            recepciones = recepciones.filter(
                proveedor_id=filtros['proveedor']
            )

        if 'orden' in filtros:

            recepciones = recepciones.filter(
                orden_id=filtros['orden']
            )

        if 'compra_directa' in filtros:

            recepciones = recepciones.filter(
                orden__isnull=filtros['compra_directa']
            )

        recepciones = aplicar_filtro_fechas(
            recepciones,
            filtros,
            'fecha_recepcion'
        )

        return respuesta_paginada(
            request,
            recepciones,
            RecepcionMercanciaSerializer,
            self
        )

    def post(self, request):

        serializer = RegistrarRecepcionSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        try:

            recepcion, creada = registrar_recepcion(
                usuario=request.user,
                proveedor_id=datos['proveedor'],
                orden_id=datos['orden'],
                clave_operacion=datos['clave_operacion'],
                fecha_recepcion=datos['fecha_recepcion'],
                referencia=datos['referencia'],
                observaciones=datos['observaciones'],
                detalles=datos['detalles']
            )

        except ErrorCompra as error:

            return respuesta_error_compra(error)

        except IntegrityError:

            return respuesta_conflicto()

        recepcion = consultar_recepciones().get(
            pk=recepcion.pk
        )

        orden_actualizada = None

        if recepcion.orden_id is not None:

            orden = consultar_ordenes().get(
                pk=recepcion.orden_id
            )

            orden_actualizada = OrdenCompraSerializer(
                orden
            ).data

        mensaje = (
            'Recepción registrada correctamente.'
            if creada
            else 'La recepción ya estaba registrada.'
        )

        return Response(
            {
                'message': mensaje,
                'creada': creada,
                'recepcion': RecepcionMercanciaSerializer(
                    recepcion
                ).data,
                'orden': orden_actualizada
            },
            status=(
                status.HTTP_201_CREATED
                if creada
                else status.HTTP_200_OK
            )
        )


# =====================================================
# RECEPCIONES - DETALLE
# =====================================================

class RecepcionMercanciaDetalleView(APIView):

    permission_classes = [EsAdministrador]

    def get(self, request, id):

        recepcion = get_object_or_404(
            consultar_recepciones(),
            pk=id
        )

        return Response({
            'recepcion': RecepcionMercanciaSerializer(
                recepcion
            ).data
        })