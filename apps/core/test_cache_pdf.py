from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from django.db.models import ImageField
from django.db.models.fields.files import ImageFieldFile
from django.test import SimpleTestCase, override_settings
from PIL import Image

from . import pdf
from .tenancy import usando_tenant


@override_settings(STORAGES={'default': {
    'BACKEND': 'storages.backends.s3.S3Storage',
    'OPTIONS': {'bucket_name': 'prueba', 'location': 'prefijo', 'access_key': 'test',
                'secret_key': 'test', 'region_name': 'auto', 'signature_version': 's3v4',
                'endpoint_url': 'https://prueba.invalid'},
}})
class CachePDFTests(SimpleTestCase):
    def setUp(self):
        pdf._cache_pdf.clear()
        self.addCleanup(pdf._cache_pdf.clear)
        self.tenant = SimpleNamespace(pk=1)
        self.enterContext(usando_tenant(self.tenant))
        self.perfil = SimpleNamespace(pk=3, tenant_id=1, actualizado_en=1,
                                      _meta=SimpleNamespace(label_lower='equipo.perfilprofesional'))
        self.imagen = ImageFieldFile(self.perfil, ImageField(name='firma'), 'marca.png')
        buffer = BytesIO()
        Image.new('RGB', (5, 5)).save(buffer, format='PNG')
        self.datos = buffer.getvalue()
        self.cliente = self.enterContext(patch.object(pdf, '_cliente_pdf')).return_value
        self.cliente.get_object.side_effect = lambda **kw: {
            'Body': BytesIO(self.datos), 'ResponseMetadata': {'RetryAttempts': 0}}

    def test_reutiliza_y_actualiza(self):
        with pdf.medir_pdf('recipe'):
            self.assertEqual(pdf.archivo_bytes(self.imagen), self.datos)
            self.assertEqual(pdf.archivo_bytes(self.imagen), self.datos)
        with pdf.medir_pdf('recipe'):
            self.assertEqual(pdf.archivo_bytes(self.imagen), self.datos)
            self.assertEqual(pdf._medicion_pdf.get().cache, 1)
        self.cliente.get_object.assert_called_once_with(Bucket='prueba', Key='prefijo/marca.png')
        self.perfil.actualizado_en = 2
        pdf.archivo_bytes(self.imagen)
        self.imagen.name = 'otra.png'
        pdf.archivo_bytes(self.imagen)
        self.assertEqual(self.cliente.get_object.call_count, 3)

    def test_aislamiento(self):
        pdf.archivo_bytes(self.imagen)
        self.perfil.pk = 4
        pdf.archivo_bytes(self.imagen)
        with usando_tenant(None):
            self.assertIsNone(pdf.archivo_bytes(self.imagen))
        with usando_tenant(SimpleNamespace(pk=2)):
            self.assertIsNone(pdf.archivo_bytes(self.imagen))
            self.perfil.tenant_id = 2
            self.assertEqual(pdf.archivo_bytes(self.imagen), self.datos)
        self.assertEqual(self.cliente.get_object.call_count, 3)

    def test_recuperacion(self):
        leer = self.cliente.get_object
        original = leer.side_effect
        leer.side_effect = TimeoutError
        self.assertIsNone(pdf.archivo_bytes(self.imagen))
        leer.side_effect = original
        datos, self.datos = self.datos, b'invalida'
        self.assertIsNone(pdf.archivo_bytes(self.imagen))
        self.datos = datos
        self.assertEqual(pdf.archivo_bytes(self.imagen), datos)
        self.assertEqual(leer.call_count, 3)

    def test_lectura_local_sin_r2(self):
        archivo = SimpleNamespace(storage=object(), name='local.png', open=lambda modo: BytesIO(self.datos))
        with pdf.medir_pdf('informe'):
            self.assertEqual(pdf.archivo_bytes(archivo), self.datos)
            self.assertEqual(pdf.archivo_bytes(archivo), self.datos)
            self.assertEqual(pdf._medicion_pdf.get().aciertos, 1)
        self.cliente.get_object.assert_not_called()

    def test_membrete_del_consultorio(self):
        self.perfil._meta.label_lower = 'configuracion.configuraciontenant'
        archivo = ImageFieldFile(self.perfil, ImageField(name='membrete'), 'banner.png')
        for tipo in ('recipe', 'informe'):
            with pdf.medir_pdf(tipo):
                self.assertEqual(pdf.archivo_bytes(archivo), self.datos)
        self.cliente.get_object.assert_called_once()
