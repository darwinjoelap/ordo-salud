"""
Consulta clínica (Fase 07, ADR-010).

- Se abre con una plantilla; su estructura (secciones y campos efectivos) se CONGELA en `estructura`.
- Cada sección guarda sus datos en RegistroSeccion (JSONB). Las de ámbito PACIENTE se guardan en
  RegistroSeccionPaciente (con historial) y aparecen ya llenas en la próxima consulta.
- Signos vitales, diagnósticos y medicamentos además se copian a tablas para graficar y contar.
- BORRADOR → CERRADA (inmutable; se corrige con Enmienda) · ANULADA (con motivo, nunca se borra).
"""
from django.conf import settings
from django.db import models

from apps.core.tenancy import Auditable, FueraDePapelera, TenantManager, TenantModel


class Cie10(models.Model):
    """Catálogo CIE-10 (global). Se amplía con `python manage.py importar_cie10 archivo.csv`."""
    codigo = models.CharField('Código', max_length=10, unique=True)
    descripcion = models.CharField('Descripción', max_length=300)
    busqueda = models.CharField(max_length=320, editable=False, db_index=True, default='')

    class Meta:
        verbose_name = 'Diagnóstico del catálogo'
        verbose_name_plural = 'Catálogo de diagnósticos'
        ordering = ['codigo']

    def __str__(self):
        return f'{self.codigo} {self.descripcion}'

    def save(self, *args, **kwargs):
        from apps.pacientes.models import normalizar_texto
        self.codigo = self.codigo.strip().upper()
        self.busqueda = normalizar_texto(f'{self.codigo} {self.descripcion}')
        super().save(*args, **kwargs)


class Consulta(TenantModel, Auditable):
    objects = FueraDePapelera()
    con_papelera = TenantManager()

    class Estado(models.TextChoices):
        BORRADOR = 'BORRADOR', 'En curso'
        CERRADA = 'CERRADA', 'Cerrada'
        ANULADA = 'ANULADA', 'Anulada'

    class Tipo(models.TextChoices):
        PRIMERA = 'PRIMERA', 'Primera consulta'
        CONTROL = 'CONTROL', 'Control'
        EMERGENCIA = 'EMERGENCIA', 'Emergencia'
        OTRA = 'OTRA', 'Otra'

    paciente = models.ForeignKey('pacientes.Paciente', on_delete=models.PROTECT, related_name='consultas')
    profesional = models.ForeignKey('equipo.PerfilProfesional', on_delete=models.PROTECT, related_name='consultas')
    especialidad = models.ForeignKey('plataforma.Especialidad', on_delete=models.PROTECT, related_name='+')
    plantilla = models.ForeignKey('clinica.PlantillaHistoria', on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='consultas')
    lugar = models.ForeignKey('configuracion.Lugar', on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='consultas')
    estructura = models.JSONField('Estructura congelada', default=list)
    inicio_independiente = models.UUIDField(null=True, unique=True, editable=False)
    fecha_hora = models.DateTimeField('Fecha y hora')
    tipo = models.CharField('Tipo', max_length=10, choices=Tipo.choices, default=Tipo.PRIMERA)
    estado = models.CharField('Estado', max_length=10, choices=Estado.choices, default=Estado.BORRADOR,
                              db_index=True)
    exonerada = models.BooleanField('Atención exonerada', default=False)
    motivo = models.CharField('Motivo (resumen)', max_length=300, blank=True)
    diagnostico = models.CharField('Diagnóstico principal (resumen)', max_length=300, blank=True)
    cerrada_en = models.DateTimeField('Cerrada', null=True, blank=True)
    cerrada_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='+')
    motivo_anulacion = models.CharField('Motivo de anulación', max_length=250, blank=True)
    # Observación importante (ADR-065): se muestra en la consulta siguiente; si está fija, en todas hasta soltarla
    observacion_importante = models.TextField('Observación importante', max_length=1000, blank=True)
    observacion_fija = models.BooleanField('Dejarla fija', default=False)

    class Meta:
        verbose_name = 'Consulta'
        verbose_name_plural = 'Consultas'
        ordering = ['-fecha_hora']
        indexes = [models.Index(fields=['tenant', 'paciente', '-fecha_hora'], name='consulta_paciente_fecha')]

    def __str__(self):
        return f'{self.paciente} · {self.fecha_hora:%d/%m/%Y}'

    @property
    def editable(self):
        return self.estado == self.Estado.BORRADOR


class EvaluacionPreoperatoria(TenantModel):
    """Datos quirúrgicos. El estado y la autoría viven en la consulta."""

    class Caracter(models.TextChoices):
        ELECTIVA = 'ELECTIVA', 'Electiva'
        URGENTE = 'URGENTE', 'Urgente'
        EMERGENCIA = 'EMERGENCIA', 'De emergencia'

    consulta = models.OneToOneField(Consulta, on_delete=models.PROTECT, related_name='preoperatorio')
    procedimiento = models.CharField('Procedimiento previsto', max_length=250, blank=True)
    motivo = models.TextField('Diagnóstico o motivo de la cirugía', max_length=2000, blank=True)
    caracter = models.CharField('Carácter de la cirugía', max_length=10, choices=Caracter.choices, blank=True)
    fecha_prevista = models.DateField('Fecha prevista', null=True, blank=True)
    cirujano = models.CharField('Cirujano', max_length=150, blank=True)
    centro = models.CharField('Centro quirúrgico', max_length=180, blank=True)
    anestesia = models.CharField('Anestesia prevista', max_length=150, blank=True)

    class Meta(TenantModel.Meta):
        verbose_name = 'Evaluación preoperatoria'
        verbose_name_plural = 'Evaluaciones preoperatorias'


class RegistroSeccion(TenantModel):
    consulta = models.ForeignKey(Consulta, on_delete=models.CASCADE, related_name='registros')
    seccion = models.ForeignKey('clinica.SeccionClinica', on_delete=models.PROTECT, related_name='+')
    version_seccion = models.PositiveIntegerField('Versión de la sección', default=1)
    datos = models.JSONField('Datos', default=dict, blank=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Registro de sección'
        verbose_name_plural = 'Registros de secciones'
        constraints = [models.UniqueConstraint(fields=['consulta', 'seccion'], name='registro_seccion_unico')]

    def __str__(self):
        return f'{self.consulta} · {self.seccion}'


class RegistroSeccionPaciente(TenantModel, Auditable):
    """Secciones de ámbito PACIENTE (antecedentes de especialidad). Cada cambio crea una versión nueva."""
    paciente = models.ForeignKey('pacientes.Paciente', on_delete=models.CASCADE, related_name='registros_seccion')
    seccion = models.ForeignKey('clinica.SeccionClinica', on_delete=models.PROTECT, related_name='+')
    version_seccion = models.PositiveIntegerField('Versión de la sección', default=1)
    datos = models.JSONField('Datos', default=dict, blank=True)
    vigente = models.BooleanField('Vigente', default=True, db_index=True)
    consulta = models.ForeignKey(Consulta, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        verbose_name = 'Antecedente por sección'
        verbose_name_plural = 'Antecedentes por sección'
        ordering = ['-creado_en']
        constraints = [models.UniqueConstraint(fields=['paciente', 'seccion'], condition=models.Q(vigente=True),
                                               name='registro_paciente_vigente_unico')]


class SignosVitales(TenantModel):
    consulta = models.OneToOneField(Consulta, on_delete=models.CASCADE, related_name='signos')
    paciente = models.ForeignKey('pacientes.Paciente', on_delete=models.CASCADE, related_name='signos_vitales')
    fecha = models.DateField('Fecha', db_index=True)
    peso_kg = models.DecimalField('Peso (kg)', max_digits=6, decimal_places=2, null=True, blank=True)
    talla_cm = models.DecimalField('Talla (cm)', max_digits=5, decimal_places=1, null=True, blank=True)
    imc = models.DecimalField('IMC', max_digits=5, decimal_places=1, null=True, blank=True)
    pa_sistolica = models.PositiveSmallIntegerField('PA sistólica', null=True, blank=True)
    pa_diastolica = models.PositiveSmallIntegerField('PA diastólica', null=True, blank=True)
    fc = models.PositiveSmallIntegerField('FC', null=True, blank=True)
    fr = models.PositiveSmallIntegerField('FR', null=True, blank=True)
    temperatura = models.DecimalField('Temperatura', max_digits=4, decimal_places=1, null=True, blank=True)
    spo2 = models.PositiveSmallIntegerField('SpO₂', null=True, blank=True)
    glicemia = models.PositiveSmallIntegerField('Glicemia', null=True, blank=True)
    perimetro_abdominal = models.DecimalField('Perímetro abdominal', max_digits=5, decimal_places=1, null=True,
                                              blank=True)

    class Meta:
        verbose_name = 'Signos vitales'
        verbose_name_plural = 'Signos vitales'
        ordering = ['-fecha']


class DiagnosticoConsulta(TenantModel):
    class Certeza(models.TextChoices):
        PRESUNTIVO = 'PRESUNTIVO', 'Presuntivo'
        DEFINITIVO = 'DEFINITIVO', 'Definitivo'

    consulta = models.ForeignKey(Consulta, on_delete=models.CASCADE, related_name='diagnosticos')
    paciente = models.ForeignKey('pacientes.Paciente', on_delete=models.CASCADE, related_name='diagnosticos')
    cie10 = models.ForeignKey(Cie10, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    codigo = models.CharField('Código', max_length=10, blank=True)
    descripcion = models.CharField('Diagnóstico', max_length=300)
    certeza = models.CharField('Certeza', max_length=10, choices=Certeza.choices, blank=True)
    orden = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = 'Diagnóstico'
        verbose_name_plural = 'Diagnósticos'
        ordering = ['consulta', 'orden']

    def __str__(self):
        return f'{self.codigo} {self.descripcion}'.strip()


class ItemPrescripcion(TenantModel):
    consulta = models.ForeignKey(Consulta, on_delete=models.CASCADE, related_name='medicamentos')
    paciente = models.ForeignKey('pacientes.Paciente', on_delete=models.CASCADE, related_name='medicamentos')
    medicamento = models.CharField('Medicamento', max_length=200)
    dosis = models.CharField('Dosis', max_length=100, blank=True)
    frecuencia = models.CharField('Frecuencia', max_length=100, blank=True)
    duracion = models.CharField('Duración', max_length=100, blank=True)
    cantidad = models.CharField('Cantidad', max_length=60, blank=True)
    indicacion = models.TextField('Indicación', blank=True)
    orden = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = 'Medicamento indicado'
        verbose_name_plural = 'Medicamentos indicados'
        ordering = ['consulta', 'orden']

    def __str__(self):
        return self.medicamento


class Enmienda(TenantModel, Auditable):
    """Corrección de una consulta cerrada: queda el antes y el después, con motivo y autor."""
    consulta = models.ForeignKey(Consulta, on_delete=models.PROTECT, related_name='enmiendas')
    seccion = models.ForeignKey('clinica.SeccionClinica', on_delete=models.PROTECT, related_name='+')
    motivo = models.CharField('Motivo', max_length=300)
    antes = models.JSONField('Antes', default=dict)
    despues = models.JSONField('Después', default=dict)

    class Meta:
        verbose_name = 'Enmienda'
        verbose_name_plural = 'Enmiendas'
        ordering = ['-creado_en']


def _ruta_adjunto(instancia, archivo):
    """Nombre aleatorio: la ruta no revela al paciente ni el nombre original (que queda en `nombre`)."""
    import uuid
    from pathlib import Path
    extension = Path(archivo).suffix.lower()[:10]
    return f'ordo-salud/{instancia.tenant.slug}/pacientes/{instancia.paciente_id}/{uuid.uuid4().hex}{extension}'


class Adjunto(TenantModel, Auditable):
    """Archivo del paciente (resultados, imágenes). Se sirve SOLO por la vista con permiso (ADR-017)."""
    paciente = models.ForeignKey('pacientes.Paciente', on_delete=models.CASCADE, related_name='adjuntos')
    consulta = models.ForeignKey(Consulta, on_delete=models.SET_NULL, null=True, blank=True, related_name='adjuntos')
    archivo = models.FileField('Archivo', upload_to=_ruta_adjunto)
    nombre = models.CharField('Nombre', max_length=200)
    descripcion = models.CharField('Descripción', max_length=250, blank=True)
    tipo_contenido = models.CharField(max_length=100, blank=True)
    tamano = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = 'Adjunto'
        verbose_name_plural = 'Adjuntos'
        ordering = ['-creado_en']

    def __str__(self):
        return self.nombre


class ValoracionPreoperatoria(TenantModel, Auditable):
    """Versión de la valoración manual. Cada guardado clínico agrega una versión."""

    evaluacion = models.ForeignKey(EvaluacionPreoperatoria, on_delete=models.PROTECT, related_name='valoraciones')
    datos = models.JSONField(default=dict)
    motivo_enmienda = models.CharField(max_length=300, blank=True)

    class Meta(TenantModel.Meta):
        ordering = ['-pk']


class EstudioCatalogo(TenantModel, Auditable):
    """Examen configurable por consultorio; nunca equivale a un servicio de cobro."""

    class Categoria(models.TextChoices):
        LABORATORIO = 'LAB', 'Laboratorio'
        ECG = 'ECG', 'Electrocardiograma'
        RADIOGRAFIA = 'RX', 'Radiografía / imágenes'
        OTRO = 'OTRO', 'Otros estudios'

    nombre = models.CharField(max_length=200)
    nombre_normalizado = models.CharField(max_length=220, editable=False)
    categoria = models.CharField(max_length=4, choices=Categoria.choices)
    descripcion = models.CharField(max_length=500, blank=True)
    activo = models.BooleanField(default=True)

    class Meta(TenantModel.Meta):
        ordering = ['categoria', 'nombre']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'nombre_normalizado'],
                                    name='estudio_catalogo_tenant_nombre_unico'),
        ]

    def save(self, *args, **kwargs):
        import unicodedata
        nombre = ' '.join((self.nombre or '').split())
        self.nombre = nombre
        normalizado = unicodedata.normalize('NFKD', nombre.casefold())
        self.nombre_normalizado = ''.join(
            letra for letra in normalizado if not unicodedata.combining(letra)
        )
        if kwargs.get('update_fields') is not None and 'nombre' in kwargs['update_fields']:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'nombre_normalizado'}
        super().save(*args, **kwargs)

    def __str__(self):
        return self.nombre


class EstudioPreoperatorio(TenantModel):
    class Tipo(models.TextChoices):
        LABORATORIO = 'LAB', 'Laboratorio'
        ECG = 'ECG', 'ECG'
        RADIOGRAFIA = 'RX', 'Radiografía'
        OTRO = 'OTRO', 'Otro estudio'

    valoracion = models.ForeignKey(ValoracionPreoperatoria, on_delete=models.PROTECT, related_name='estudios')
    catalogo = models.ForeignKey(EstudioCatalogo, on_delete=models.PROTECT, blank=True, null=True,
                                related_name='registros_preoperatorios')
    nombre = models.CharField(max_length=200, blank=True)
    tipo = models.CharField(max_length=4, choices=Tipo.choices)
    fecha = models.DateField(null=True, blank=True)
    resultado = models.TextField(max_length=3000, blank=True, default='')
    unidad = models.CharField(max_length=40, blank=True)
    observaciones = models.TextField(max_length=2000, blank=True)
    adjuntos = models.ManyToManyField(Adjunto, blank=True, related_name='+')

    class Meta(TenantModel.Meta):
        ordering = ['pk']

    def get_tipo_display(self):
        """Nombre y unidad congelados para el informe; compatible con estudios antiguos."""
        nombre = self.nombre or dict(self.Tipo.choices).get(self.tipo, self.tipo)
        return f'{nombre} ({self.unidad})' if self.unidad else nombre


class InformePreoperatorio(TenantModel):
    """Copias emitidas, con y sin firma, protegidas por el acceso a DocumentoEmitido."""

    evaluacion = models.ForeignKey(EvaluacionPreoperatoria, on_delete=models.PROTECT, related_name='informes')
    documento = models.OneToOneField('documentos.DocumentoEmitido', on_delete=models.PROTECT,
                                      related_name='informe_preoperatorio')
    revision = models.PositiveIntegerField()
    fuente = models.CharField(max_length=80)
    pdf_firmado = models.BinaryField(editable=False)
    pdf_sin_firma = models.BinaryField(editable=False)

    class Meta(TenantModel.Meta):
        ordering = ['-revision']
        constraints = [
            models.UniqueConstraint(fields=['evaluacion', 'revision'], name='preoperatorio_informe_revision_unica'),
            models.UniqueConstraint(fields=['evaluacion', 'fuente'], name='preoperatorio_informe_fuente_unica'),
        ]


class NotaEvolucion(TenantModel, Auditable):
    """Nota corta con fecha agregada a una consulta (también cerrada): «Se entrega Holter con resultado normal…».
    No cambia la consulta: sale al pie del informe y en la historia."""
    consulta = models.ForeignKey(Consulta, on_delete=models.CASCADE, related_name='notas_evolucion')
    paciente = models.ForeignKey('pacientes.Paciente', on_delete=models.CASCADE, related_name='notas_evolucion')
    fecha = models.DateField('Fecha')
    texto = models.TextField('Nota')

    class Meta:
        verbose_name = 'Nota de evolución'
        verbose_name_plural = 'Notas de evolución'
        ordering = ['fecha', 'creado_en']

    def __str__(self):
        return f'{self.fecha:%d/%m/%Y} · {self.texto[:40]}'
