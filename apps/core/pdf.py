"""
Piezas comunes de los PDF (adaptado de Ordo). TODOS los documentos usan encabezado_tenant() y pie_tenant()
para que la Configuración del consultorio y el perfil del profesional se reflejen en récipes e informes.
"""
import logging
import re
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256

from io import BytesIO
from time import perf_counter

from django.core.cache.backends.locmem import LocMemCache
from django.core.files.storage import default_storage
from storages.backends.s3 import S3Storage
from storages.utils import clean_name
from botocore.config import Config

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import HRFlowable, Image, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.platypus import Paragraph as _Paragraph

from .tenancy import tenant_actual

# Un «&» o «<» sueltos en datos escritos por el usuario rompen el marcado de ReportLab: se escapan aquí.
_AMP_SUELTO = re.compile(r'&(?!(?:[A-Za-z][A-Za-z0-9]*|#[0-9]+|#x[0-9A-Fa-f]+);)')
_MENOR_SUELTO = re.compile(r'<(?!/?(?:b|i|u|br|font|super|sub|strike|a|para|span|nobr)\b[^<>]*>)')


def texto_seguro(texto):
    return _MENOR_SUELTO.sub('&lt;', _AMP_SUELTO.sub('&amp;', str(texto)))


class Paragraph(_Paragraph):
    """Paragraph que tolera «&» y «<» en los datos. TODOS los PDF importan este."""

    def __init__(self, text, *args, **kwargs):
        super().__init__(texto_seguro(text), *args, **kwargs)


ESTILOS = getSampleStyleSheet()
ESTILO_NOMBRE = ParagraphStyle('nombre', parent=ESTILOS['Heading2'], spaceAfter=2, leading=17)
ESTILO_DATO = ParagraphStyle('dato', parent=ESTILOS['Normal'], fontSize=8.5, leading=11,
                             textColor=colors.HexColor('#4B5563'))
ESTILO_CELDA = ParagraphStyle('celda', parent=ESTILOS['Normal'], fontSize=9, leading=11.5)
ESTILO_DATO_DER = ParagraphStyle('dato_der', parent=ESTILO_DATO, alignment=TA_RIGHT)
ESTILO_CENTRO = ParagraphStyle('centro', parent=ESTILO_DATO, alignment=TA_CENTER)


logger = logging.getLogger(__name__)


@dataclass
class _MedicionPDF:
    imagenes: dict[tuple[int, str, int, object], bytes | None] = field(default_factory=dict)
    aciertos: int = 0
    cache: int = 0
    fallos: int = 0
    segundos_lectura: float = 0
    segundos_renderizado: float = 0


_medicion_pdf: ContextVar[_MedicionPDF | None] = ContextVar('medicion_pdf', default=None)


@contextmanager
def medir_pdf(tipo):
    """Reutiliza imágenes y mide solo durante la generación de este documento."""
    medicion = _MedicionPDF()
    token = _medicion_pdf.set(medicion)
    inicio = perf_counter()
    try:
        yield
    finally:
        _medicion_pdf.reset(token)
        logger.info(
            'PDF tipo=%s total_ms=%.1f lectura_ms=%.1f renderizado_ms=%.1f lecturas=%d reutilizadas=%d fallos=%d cache=%d',
            tipo, (perf_counter() - inicio) * 1000, medicion.segundos_lectura * 1000,
            medicion.segundos_renderizado * 1000, len(medicion.imagenes), medicion.aciertos, medicion.fallos, medicion.cache,
        )


def renderizar_pdf(plantilla, contenido):
    medicion = _medicion_pdf.get()
    if medicion is None:
        return plantilla.build(contenido)
    inicio = perf_counter()
    try:
        return plantilla.build(contenido)
    finally:
        medicion.segundos_renderizado += perf_counter() - inicio


def imagen_ajustada(archivo, ancho_max, alto_max):
    """Image de ReportLab a escala, o None si no hay archivo o está dañado (nunca impide el PDF)."""
    datos = archivo_bytes(archivo)
    if datos is None:
        return None
    try:
        buffer = BytesIO(datos)
        ancho, alto = ImageReader(buffer).getSize()
        escala = min(ancho_max / ancho, alto_max / alto)
        buffer.seek(0)
        return Image(buffer, width=ancho * escala, height=alto * escala)
    except Exception:  # noqa: BLE001
        return None


def _color(config):
    return colors.HexColor(getattr(config, 'color_primario', '') or '#145F8F')


# Solo imágenes institucionales en memoria privada del proceso, hasta 24 MiB.
_cache_pdf = LocMemCache('ordo-imagenes-pdf', {'TIMEOUT': 900, 'MAX_ENTRIES': 24})
_campos_pdf = {
    'equipo.perfilprofesional': {'logo', 'membrete', 'firma', 'sello'},
    'configuracion.configuraciontenant': {'logo', 'logo_pdf', 'membrete'},
}


@lru_cache(maxsize=1)
def _cliente_pdf():
    """Cliente exclusivo de lectura. No modifica los tiempos de adjuntos ni de cargas."""
    from django.conf import settings
    opciones = settings.STORAGES['default']['OPTIONS']
    config = Config(signature_version='s3v4', connect_timeout=2, read_timeout=3,
                    retries={'mode': 'standard', 'total_max_attempts': 2})
    return S3Storage(**opciones, client_config=config).connection.meta.client


def _clave_pdf(archivo, campo):
    instancia = getattr(archivo, 'instance', None)
    modelo = getattr(getattr(instancia, '_meta', None), 'label_lower', '')
    if campo not in _campos_pdf.get(modelo, ()):
        return None
    tenant = tenant_actual()
    if not tenant or tenant.pk != instancia.tenant_id:
        raise PermissionError
    if not instancia.pk or not instancia.actualizado_en or not archivo._committed:
        return None
    partes = (tenant.pk, modelo, instancia.pk, instancia.actualizado_en, campo, archivo.name)
    return sha256(repr(partes).encode()).hexdigest()


def archivo_bytes(archivo):
    """Reutiliza por documento y, para imágenes versionadas de R2, entre documentos."""
    if not archivo:
        return None
    medicion = _medicion_pdf.get()
    clave = (id(archivo.storage), archivo.name, id(getattr(archivo, 'instance', None)),
             getattr(tenant_actual(), 'pk', None))
    if medicion is not None and clave in medicion.imagenes:
        medicion.aciertos += 1
        return medicion.imagenes[clave]
    datos = _leer_imagen(archivo, medicion)
    if medicion is not None:
        medicion.imagenes[clave] = datos
        if datos is None:
            medicion.fallos += 1
    return datos


def _leer_imagen(archivo, medicion=None):
    inicio = perf_counter()
    campo = getattr(getattr(archivo, 'field', None), 'name', '')
    etiqueta = campo if any(campo in campos for campos in _campos_pdf.values()) else 'otra'
    estado = 'directa'
    intentos_extra = 0
    try:
        clave = None
        if archivo.storage is default_storage and isinstance(default_storage, S3Storage):
            clave = _clave_pdf(archivo, campo)
        if clave:
            datos = _cache_pdf.get(clave)
            if datos is not None:
                estado = 'cache'
                if medicion is not None:
                    medicion.cache += 1
                return datos
            # Un GET directo evita el HEAD y las transferencias multipart de S3File.
            estado = 'r2'
            ruta = archivo.storage._normalize_name(clean_name(archivo.name))
            respuesta = _cliente_pdf().get_object(Bucket=archivo.storage.bucket_name, Key=ruta)
            intentos_extra = respuesta['ResponseMetadata']['RetryAttempts']
            with closing(respuesta['Body']) as origen:
                datos = origen.read()
        else:
            with archivo.open('rb') as origen:
                datos = origen.read()
        ImageReader(BytesIO(datos)).getSize()
        if clave and len(datos) <= 1024 * 1024:
            _cache_pdf.set(clave, datos)
        return datos
    except Exception as exc:  # Una imagen ausente o dañada no impide el PDF.
        estado = type(exc).__name__
        return None
    finally:
        segundos = perf_counter() - inicio
        if medicion is not None:
            medicion.segundos_lectura += segundos
            logger.info('Imagen PDF campo=%s estado=%s ms=%.1f reintentos=%d',
                        etiqueta, estado, segundos * 1000, intentos_extra)


def png_tenue(datos, opacidad=0.08, max_px=600):
    """Versión transparente de una imagen para la marca de agua (como Pediae)."""
    if not datos:
        return None
    try:
        from PIL import Image as PILImage
        img = PILImage.open(BytesIO(datos)).convert('RGBA')
        img.thumbnail((max_px, max_px))
        alfa = img.getchannel('A').point(lambda v: int(v * opacidad))
        img.putalpha(alfa)
        salida = BytesIO()
        img.save(salida, 'PNG')
        return salida.getvalue()
    except Exception:  # noqa: BLE001
        return None


def logo_de(tenant, profesional=None):
    """Logo para encabezado y marca de agua: el del profesional; si no tiene, el del consultorio."""
    if profesional is not None and profesional.logo:
        return profesional.logo
    config = tenant.configuracion
    return config.logo_pdf or config.logo or None


def banner_de(tenant, profesional=None):
    if profesional is not None and profesional.usar_membrete_propio and profesional.membrete:
        return profesional.membrete
    return tenant.configuracion.membrete or None


def marca_agua_de(tenant, profesional=None):
    """Bytes PNG tenues para el fondo, o None si el profesional la desactivó o no hay logo."""
    if profesional is not None and not profesional.marca_agua:
        return None
    return png_tenue(archivo_bytes(logo_de(tenant, profesional)))


def dibujar_marca_agua(canvas, datos, cx, cy, lado):
    if datos:
        canvas.drawImage(ImageReader(BytesIO(datos)), cx - lado / 2, cy - lado / 2, width=lado, height=lado,
                         mask='auto', preserveAspectRatio=True)


def dibujar_firma(canvas, profesional, cx, y, firma=None, sello=None, ancho_linea=60 * mm):
    """
    Bloque de firma dibujado en el canvas (fijo al pie, como Pediae): de abajo hacia arriba, registros,
    especialidad, nombre, la raya y sobre ella la firma; el sello a la derecha de la raya.
    """
    if profesional is None:
        return
    lineas = [(profesional.registros_texto, 'Helvetica', 7.5), (profesional.especialidad_texto, 'Helvetica', 7.5),
              (profesional.nombre_con_titulo, 'Helvetica-Bold', 9)]
    for texto, fuente, tamano in lineas:
        if not texto:
            continue
        canvas.setFont(fuente, tamano)
        canvas.setFillColor(colors.HexColor('#4B5E6D') if fuente == 'Helvetica' else colors.HexColor('#10222F'))
        canvas.drawCentredString(cx, y, texto)
        y += tamano + 3
    y += 2
    canvas.setStrokeColor(colors.HexColor('#7C8A86'))
    canvas.setLineWidth(0.6)
    canvas.line(cx - ancho_linea / 2, y, cx + ancho_linea / 2, y)
    if firma:
        canvas.drawImage(ImageReader(BytesIO(firma)), cx - 24 * mm, y + 1, width=48 * mm, height=17 * mm,
                         mask='auto', preserveAspectRatio=True)
    if sello:
        canvas.drawImage(ImageReader(BytesIO(sello)), cx + ancho_linea / 2 + 2 * mm, y - 12 * mm, width=24 * mm,
                         height=24 * mm, mask='auto', preserveAspectRatio=True)


def encabezado_tenant(tenant, titulo='', subtitulo='', profesional=None):
    """
    Flowables del encabezado (estilo Pediae). Con banner (del profesional si lo activó, si no del consultorio)
    se usa la imagen. Si no: logo + nombre grande del profesional + especialidad + credenciales + registros,
    y debajo consultorio, dirección y teléfono. A la derecha, el título del documento.
    """
    config = tenant.configuracion
    color = _color(config)
    banner = imagen_ajustada(banner_de(tenant, profesional), 186 * mm, 32 * mm)

    derecha = []
    if titulo:
        derecha.append(Paragraph(f'<b>{titulo}</b>', ParagraphStyle('t', parent=ESTILOS['Heading3'],
                                                                    alignment=TA_RIGHT, textColor=color)))
    if subtitulo:
        derecha.append(Paragraph(subtitulo, ESTILO_DATO_DER))

    if banner:
        elementos = [banner, Spacer(1, 2 * mm)]
        if derecha:
            elementos.append(Table([[derecha]], colWidths=[186 * mm]))
        return elementos + [HRFlowable(width='100%', thickness=1.2, color=color), Spacer(1, 4 * mm)]

    estilo_nombre = ParagraphStyle('n', parent=ESTILO_NOMBRE, fontSize=16, leading=19, textColor=color)
    datos = []
    if profesional is not None:
        datos.append(Paragraph(profesional.nombre_con_titulo, estilo_nombre))
        for linea in (profesional.especialidad_texto, profesional.credenciales, profesional.registros_texto):
            if linea:
                datos.append(Paragraph(linea, ESTILO_DATO))
        datos.append(Spacer(1, 1.5 * mm))
        datos.append(Paragraph(f'<b>{config.nombre_display}</b>', ESTILO_DATO))
    else:
        datos.append(Paragraph(config.nombre_display, estilo_nombre))
    if config.rif:
        datos.append(Paragraph(f'RIF: {config.rif}', ESTILO_DATO))
    if config.direccion:
        datos.append(Paragraph(config.direccion.replace('\n', '<br/>'), ESTILO_DATO))
    telefono = (profesional.telefono_consulta if profesional is not None else '') or config.telefono
    contacto = ' · '.join(x for x in [telefono, config.email] if x)
    if contacto:
        datos.append(Paragraph(contacto, ESTILO_DATO))

    logo = imagen_ajustada(logo_de(tenant, profesional), 24 * mm, 24 * mm)
    celdas = [logo, datos, derecha] if logo else [datos, derecha]
    if logo:
        ancho_logo = logo.drawWidth + 5 * mm
        anchos = [ancho_logo, 130 * mm - ancho_logo, 56 * mm]
    else:
        anchos = [120 * mm, 66 * mm]
    tabla = Table([celdas], colWidths=anchos)
    tabla.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('VALIGN', (-1, 0), (-1, 0), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
    ]))
    return [tabla, Spacer(1, 3 * mm), HRFlowable(width='100%', thickness=1.4, color=color), Spacer(1, 5 * mm)]


def bloque_firma(profesional, incluir_firma=True):
    """Firma y sello del profesional sobre la línea, con nombre, especialidad y registros debajo."""
    if profesional is None:
        return []
    firma = imagen_ajustada(profesional.firma, 50 * mm, 22 * mm) if incluir_firma else None
    sello = imagen_ajustada(profesional.sello, 32 * mm, 28 * mm) if incluir_firma else None
    imagenes = [x for x in (firma, sello) if x]
    filas = []
    if imagenes:
        filas.append([Table([imagenes], colWidths=[(x.drawWidth + 4 * mm) for x in imagenes])])
    else:
        filas.append([Spacer(1, 16 * mm)])
    filas.append([HRFlowable(width=70 * mm, thickness=0.8, color=colors.HexColor('#374151'))])
    filas.append([Paragraph(f'<b>{profesional.nombre_con_titulo}</b>', ESTILO_CENTRO)])
    for linea in (profesional.especialidad_texto, profesional.registros_texto):
        if linea:
            filas.append([Paragraph(linea, ESTILO_CENTRO)])
    tabla = Table(filas, colWidths=[80 * mm], hAlign='CENTER')
    tabla.setStyle(TableStyle([('ALIGN', (0, 0), (-1, -1), 'CENTER'), ('TOPPADDING', (0, 0), (-1, -1), 1),
                               ('BOTTOMPADDING', (0, 0), (-1, -1), 1)]))
    return [Spacer(1, 10 * mm), tabla]


def pie_tenant(tenant):
    """Función para onPage: pie con el texto del consultorio y la marca del producto, discreta."""
    config = tenant.configuracion

    def dibujar(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(colors.HexColor('#6B7280'))
        if config.pie_documentos:
            canvas.drawString(doc.leftMargin, 12 * mm, config.pie_documentos[:150])
        canvas.drawRightString(doc.pagesize[0] - doc.rightMargin, 12 * mm,
                               f'Página {doc.page} · Ordo Salud')
        canvas.restoreState()
    return dibujar


def documento(buffer, titulo_pdf='Documento', horizontal=False, media_carta=False):
    from reportlab.lib.pagesizes import landscape
    tamano = (letter[0], letter[1] / 2) if media_carta else letter
    if horizontal:
        tamano = landscape(tamano)
    return SimpleDocTemplate(buffer, pagesize=tamano, title=titulo_pdf,
                             leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=20 * mm)


def nombre_archivo(*partes, extension='pdf'):
    """Une las partes con «_»: REC-2026-00012_Maria-Perez_2026-10-20.pdf"""
    import unicodedata
    from datetime import date, datetime
    limpias = []
    for x in partes:
        if isinstance(x, (date, datetime)):
            x = x.strftime('%Y-%m-%d')
        x = unicodedata.normalize('NFKD', str(x or '')).encode('ascii', 'ignore').decode().replace(' ', '-')
        x = ''.join(c for c in x if c.isalnum() or c in '-.').strip('-.')
        if x:
            limpias.append(x)
    return '_'.join(limpias) + f'.{extension}'


def respuesta_pdf(contenido, *partes):
    """PDF en línea, nunca en caché (cada vez que se abre sale la versión actual)."""
    from django.http import HttpResponse
    r = HttpResponse(contenido, content_type='application/pdf')
    r['Content-Disposition'] = f'inline; filename="{nombre_archivo(*partes)}"'
    r['Cache-Control'] = 'no-store, max-age=0'
    return r

