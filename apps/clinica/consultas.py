"""
Servicios de la consulta clínica (Fase 07). Toda escritura de una consulta pasa por aquí.
"""
import contextlib
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.excepciones import ErrorDeNegocio
from apps.core.fechas import edad_meses
from apps.core.permisos import es_soporte, puede_usar_preoperatorio
from apps.pacientes.models import AntecedenteBase, Paciente

from . import esquemas, preoperatorio, registro
from .models import (
    Cie10,
    Consulta,
    DiagnosticoConsulta,
    Enmienda,
    ItemPrescripcion,
    PlantillaHistoria,
    RegistroSeccion,
    RegistroSeccionPaciente,
    SeccionClinica,
    SignosVitales,
)
from .models.consulta import EvaluacionPreoperatoria


ANTECEDENTES = 'nucleo.antecedentes'
# Campos que otras secciones de ficha muestran pero que viven en un solo lugar (p. ej. «Antecedentes personales»
# de ginecología): se leen y se guardan en Antecedentes generales o en los datos del paciente.
VINCULADOS = {'alergias': 'antecedente', 'medicacion_actual': 'antecedente', 'enfermedades_cronicas': 'antecedente',
              'cirugias': 'antecedente', 'grupo_sanguineo': 'paciente'}
CAMPOS_ANTECEDENTES = ['alergias', 'medicacion_actual', 'enfermedades_cronicas', 'cirugias', 'hospitalizaciones',
                       'transfusiones', 'habitos', 'antecedentes_familiares', 'otros']


# ── Permisos sobre una consulta ───────────────────────────────────────────────

def _borrador_preoperatorio_bloqueado(membresia, consulta):
    return (consulta.editable and hasattr(consulta, 'preoperatorio')
            and not puede_usar_preoperatorio(membresia))


def puede_ver(membresia, consulta):
    """Visibilidad configurable por consultorio (ADR-008), con permiso para borradores preoperatorios."""
    if _borrador_preoperatorio_bloqueado(membresia, consulta):
        return False
    if es_soporte(membresia):
        return True
    perfil = membresia.perfil_activo if membresia else None
    if perfil is None:
        return False
    if consulta.profesional_id == perfil.pk:
        return True
    modo = consulta.tenant.configuracion.visibilidad_historia
    if modo == 'COMPARTIDA':
        return True
    if modo == 'POR_ESPECIALIDAD':
        return consulta.especialidad_id == perfil.especialidad_id
    return False


def puede_editar(membresia, consulta):
    if not consulta.editable or _borrador_preoperatorio_bloqueado(membresia, consulta):
        return False
    if es_soporte(membresia):
        return True
    perfil = membresia.perfil_activo if membresia else None
    return perfil is not None and consulta.profesional_id == perfil.pk


# ── Abrir ─────────────────────────────────────────────────────────────────────

def plantilla_para(profesional, especialidad=None):
    """La predeterminada propia del profesional; si no tiene, la predeterminada de la clínica."""
    especialidad = especialidad or profesional.especialidad
    qs = PlantillaHistoria.objects.filter(especialidad=especialidad, activa=True)
    return (qs.filter(profesional=profesional, es_predeterminada=True).first()
            or qs.filter(profesional__isnull=True, es_predeterminada=True).first()
            or qs.filter(profesional__isnull=True).first())


def _estructura_seccion(seccion, *, obligatoria=False, colapsada=False, ajustes=None):
    return {
        'seccion_id': seccion.pk, 'codigo': seccion.codigo, 'nombre': seccion.nombre,
        'version': seccion.version, 'ambito': seccion.ambito,
        'obligatoria': obligatoria, 'colapsada': colapsada,
        'campos': esquemas.campos_efectivos(seccion.esquema, ajustes),
    }


def congelar_estructura(plantilla):
    return [_estructura_seccion(item.seccion, obligatoria=item.obligatoria, colapsada=item.colapsada,
                                ajustes=item.ajustes)
            for item in plantilla.items.select_related('seccion').order_by('orden', 'id') if item.seccion.activa]


def _estructura_preoperatoria():
    secciones = {s.codigo: s for s in SeccionClinica.objects.filter(
        codigo__in=preoperatorio.SECCIONES, activa=True, tenant__isnull=True)}
    if len(secciones) != len(preoperatorio.SECCIONES):
        raise ErrorDeNegocio('Faltan secciones clínicas comunes para iniciar la evaluación.')
    return [_estructura_seccion(secciones[codigo]) for codigo in preoperatorio.SECCIONES]


@transaction.atomic
def abrir_consulta(*, paciente, profesional, plantilla=None, tipo=Consulta.Tipo.PRIMERA, lugar=None,
                   fecha_hora=None, inicio_independiente=None, es_preoperatoria=False, exonerada=False):
    if not es_preoperatoria:
        plantilla = plantilla or plantilla_para(profesional)
    if plantilla is None and not es_preoperatoria:
        raise ErrorDeNegocio('No hay plantillas de historia para tu especialidad. Crea una en «Plantillas».')
    if plantilla and plantilla.profesional_id not in (None, profesional.pk):
        raise ErrorDeNegocio('Esa plantilla es de otro profesional.')
    if paciente.activo and not Paciente.disponible_para_atencion(paciente.pk):
        raise ErrorDeNegocio('El paciente no está disponible.')
    if not paciente.activo:
        raise ErrorDeNegocio('El paciente está inactivo.')
    return Consulta.objects.create(
        paciente=paciente, profesional=profesional, especialidad=profesional.especialidad, plantilla=plantilla,
        lugar=lugar, estructura=_estructura_preoperatoria() if es_preoperatoria else congelar_estructura(plantilla),
        fecha_hora=fecha_hora or timezone.now(), tipo=tipo,
        inicio_independiente=inicio_independiente, exonerada=exonerada)


def consulta_nueva(*, paciente, profesional, plantilla=None, tipo=Consulta.Tipo.PRIMERA, lugar=None,
                   es_preoperatoria=False):
    """Consulta SIN guardar, con la estructura de la plantilla: para mostrar el formulario completo antes de
    crearla (así se puede llenar sin conexión y se crea al enviarse)."""
    if not es_preoperatoria:
        plantilla = plantilla or plantilla_para(profesional)
    if plantilla is None and not es_preoperatoria:
        raise ErrorDeNegocio('No hay plantillas de historia para tu especialidad. Crea una en «Plantillas».')
    return Consulta(paciente=paciente, profesional=profesional, especialidad=profesional.especialidad,
                    plantilla=plantilla, lugar=lugar, tipo=tipo, fecha_hora=timezone.now(), tenant=paciente.tenant,
                    estructura=_estructura_preoperatoria() if es_preoperatoria else congelar_estructura(plantilla))


@transaction.atomic
def iniciar_consulta(*, paciente, profesional, plantilla, tipo, lugar, cita=None, fecha_hora=None,
                     inicio_independiente=None, es_preoperatoria=False, exonerada=False):
    """Serializa por paciente y reconoce el inicio por cita o por UUID independiente."""
    from apps.agenda.models import Cita
    from apps.agenda.servicios import vincular_consulta
    from apps.cobros.servicios import bloquear_cuenta

    if (cita is None) == (inicio_independiente is None):
        raise ErrorDeNegocio('Elige iniciar desde la cita o crear una consulta independiente.')
    fecha_hora = fecha_hora or timezone.now()
    paciente = bloquear_cuenta(paciente.pk)
    if profesional.tenant_id != paciente.tenant_id or not profesional.activo or not profesional.membresia.activa:
        raise ErrorDeNegocio('El profesional no está disponible en este consultorio.')
    if cita is not None:
        cita = Cita.objects.select_for_update().filter(pk=cita.pk, paciente=paciente, profesional=profesional,
                                                      especialidad=profesional.especialidad).first()
        if cita is None:
            raise ErrorDeNegocio('La cita no corresponde a este paciente o profesional.')
        if cita.consulta_id:
            previa = Consulta.objects.filter(pk=cita.consulta_id, paciente=paciente, profesional=profesional,
                                            especialidad=cita.especialidad_id).first()
            if previa is None:
                raise ErrorDeNegocio('Revisa el vínculo entre la cita y su consulta.')
            return previa, False
        if not cita.activa:
            raise ErrorDeNegocio('La cita ya no está disponible para iniciar una consulta.')
    else:
        previa = Consulta.objects.filter(paciente=paciente, profesional=profesional,
                                         inicio_independiente=inicio_independiente).first()
        if previa is not None:
            return previa, False
    consulta = abrir_consulta(paciente=paciente, profesional=profesional, plantilla=plantilla, tipo=tipo,
                              lugar=lugar, fecha_hora=fecha_hora, inicio_independiente=inicio_independiente,
                              es_preoperatoria=es_preoperatoria, exonerada=exonerada)
    if cita is not None:
        vincular_consulta(cita, consulta, profesional)
    return consulta, True


@transaction.atomic
def iniciar_consulta_completa(*, paciente, profesional, plantilla, tipo, lugar, datos_por_seccion, cita=None,
                              fecha_hora=None, cerrar=False, usuario=None, inicio_independiente=None,
                              datos_cirugia=None, exonerada=False):
    consulta, creada = iniciar_consulta(paciente=paciente, profesional=profesional, plantilla=plantilla, tipo=tipo,
                                        lugar=lugar, cita=cita, fecha_hora=fecha_hora,
                                        inicio_independiente=inicio_independiente,
                                        es_preoperatoria=datos_cirugia is not None, exonerada=exonerada)
    if not creada:
        return consulta, False
    guardar_secciones(consulta, datos_por_seccion, datos_cirugia=datos_cirugia)
    if cerrar:
        with contextlib.suppress(ErrorDeNegocio):
            cerrar_consulta(consulta, usuario)
    consulta.refresh_from_db()
    return consulta, True


def crear_consulta_completa(**datos):
    """Compatibilidad con los llamadores que solo necesitan la consulta."""
    consulta, _ = iniciar_consulta_completa(**datos)
    return consulta


# ── Leer ──────────────────────────────────────────────────────────────────────

def contexto_calculo(consulta):
    p = consulta.paciente
    contexto = {'paciente': p, 'sexo': p.sexo, 'fecha': timezone.localtime(consulta.fecha_hora).date(),
                'edad_meses': edad_meses(p.fecha_nacimiento, timezone.localtime(consulta.fecha_hora).date())}
    signos = SignosVitales.objects.filter(consulta_id=consulta.pk).first() if consulta.pk else None
    if signos is not None and signos.peso_kg and signos.talla_cm:     # superficie corporal (volúmenes indexados)
        from . import superficie
        contexto['formula_sc'] = superficie.formula_actual()
        contexto['sc'] = superficie.calcular(signos.peso_kg, signos.talla_cm, contexto['formula_sc'])
    return contexto


def datos_guardados(consulta):
    """{seccion_id: datos} de la consulta + secciones del paciente vigentes + antecedentes base."""
    datos = {r.seccion_id: r.datos for r in consulta.registros.all()} if consulta.pk else {}
    pendientes = [i for i in consulta.estructura if i['ambito'] == 'PACIENTE' and i['seccion_id'] not in datos]
    if pendientes:
        vigentes = {r.seccion_id: r.datos for r in RegistroSeccionPaciente.objects.filter(
            paciente=consulta.paciente, vigente=True, seccion_id__in=[i['seccion_id'] for i in pendientes])}
        for item in pendientes:
            if item['codigo'] == ANTECEDENTES:
                base = AntecedenteBase.objects.filter(paciente=consulta.paciente).first()
                datos[item['seccion_id']] = ({c: getattr(base, c) for c in CAMPOS_ANTECEDENTES if getattr(base, c)}
                                             if base else {})
            else:
                datos[item['seccion_id']] = leer_vinculados(consulta.paciente, item,
                                                            vigentes.get(item['seccion_id'], {}))
    return datos


def lectura(consulta):
    """Secciones con sus valores legibles (pantalla, PDF): [(item, [(campo, texto)])] sin vacías."""
    datos = datos_guardados(consulta)
    salida = []
    for item in consulta.estructura:
        valores = datos.get(item['seccion_id']) or {}
        filas = []
        for c in item['campos']:
            if c['tipo'] in esquemas.TIPOS_SIN_DATO:
                continue
            texto = esquemas.texto_valor(c, valores.get(c['clave']))
            if texto:
                filas.append((c, texto))
        if filas:
            salida.append((item, filas))
    return salida


# ── Ficha de especialidad (secciones de ámbito PACIENTE fuera de la consulta) ──

def items_ficha(codigo_especialidad):
    """Secciones PACIENTE de una especialidad (la «ficha pediátrica», «ficha ginecológica»…), como ítems."""
    secciones = (SeccionClinica.objects.visibles().filter(ambito='PACIENTE', activa=True,
                                                         especialidad__codigo=codigo_especialidad)
                 .order_by('orden', 'nombre'))
    return [{'seccion_id': s.pk, 'codigo': s.codigo, 'nombre': s.nombre, 'version': s.version, 'ambito': s.ambito,
             'obligatoria': False, 'colapsada': False, 'campos': esquemas.campos_efectivos(s.esquema)}
            for s in secciones]


def datos_ficha(paciente, items):
    ids = [i['seccion_id'] for i in items]
    datos = {r.seccion_id: r.datos for r in RegistroSeccionPaciente.objects.filter(
        paciente=paciente, seccion_id__in=ids, vigente=True)}
    for item in items:
        if _vinculados(item):
            datos[item['seccion_id']] = leer_vinculados(paciente, item, datos.get(item['seccion_id'], {}))
    return datos


def _vinculados(item):
    if item.get('codigo') == ANTECEDENTES:
        return []
    return [c['clave'] for c in item.get('campos', []) if c['clave'] in VINCULADOS]


def leer_vinculados(paciente, item, datos):
    """Pone en los datos de la sección los valores actuales de los campos vinculados."""
    claves = _vinculados(item)
    if not claves:
        return datos
    datos = dict(datos or {})
    base = AntecedenteBase.objects.filter(paciente=paciente).first()
    for c in claves:
        valor = getattr(paciente, c, '') if VINCULADOS[c] == 'paciente' else (getattr(base, c, '') if base else '')
        if valor:
            datos[c] = valor
        else:
            datos.pop(c, None)
    return datos


def _guardar_vinculados(paciente, claves, datos):
    base, _ = AntecedenteBase.objects.get_or_create(paciente=paciente)
    cambios = [c for c in claves if VINCULADOS[c] == 'antecedente' and (datos.get(c) or '') != getattr(base, c)]
    for c in cambios:
        setattr(base, c, datos.get(c) or '')
    if cambios:
        base.save()
    if 'grupo_sanguineo' in claves and (datos.get('grupo_sanguineo') or '') != paciente.grupo_sanguineo:
        paciente.grupo_sanguineo = datos.get('grupo_sanguineo') or ''
        paciente.save(update_fields=['grupo_sanguineo'])


def lectura_ficha(paciente, codigo_especialidad):
    """[(item, [(campo, texto)])] de la ficha de la especialidad, sin secciones vacías."""
    items = items_ficha(codigo_especialidad)
    datos = datos_ficha(paciente, items)
    salida = []
    for item in items:
        valores = datos.get(item['seccion_id']) or {}
        filas = [(c, esquemas.texto_valor(c, valores.get(c['clave']))) for c in item['campos']
                 if c['tipo'] not in esquemas.TIPOS_SIN_DATO and valores.get(c['clave']) not in (None, '', [])]
        if filas:
            salida.append((item, filas))
    return salida


@transaction.atomic
def guardar_ficha(paciente, items, datos_por_seccion):
    """Guarda la ficha desde la página del paciente (cada cambio deja una versión nueva, igual que en consulta)."""
    for item in items:
        if item['seccion_id'] in datos_por_seccion:
            _guardar_paciente(None, item, _sin_vacios(datos_por_seccion[item['seccion_id']]), paciente=paciente)


# ── Guardar ───────────────────────────────────────────────────────────────────

def _sin_vacios(datos):
    return {k: v for k, v in (datos or {}).items() if v not in (None, '', [], {})}


def _guardar_paciente(consulta, item, datos, paciente=None):
    paciente = paciente or consulta.paciente
    if item['codigo'] == ANTECEDENTES:
        base, _ = AntecedenteBase.objects.get_or_create(paciente=paciente)
        # Solo los campos que se mostraron: un campo oculto por la plantilla no borra lo que ya estaba
        visibles = {c['clave'] for c in item['campos']} if item.get('campos') else set(CAMPOS_ANTECEDENTES)
        cambios = [c for c in CAMPOS_ANTECEDENTES if c in visibles and (datos.get(c) or '') != getattr(base, c)]
        for c in cambios:
            setattr(base, c, datos.get(c) or '')
        if cambios:
            base.save()
        return
    vinculados = _vinculados(item)
    if vinculados:
        calculados = {c['clave'] for c in item.get('campos', []) if c['tipo'] == 'calculado'}
        if not any(k not in calculados for k in datos):
            return                      # llegó vacía (no se mostró o no se tocó): no borra nada
        _guardar_vinculados(paciente, vinculados, datos)
        datos = {k: v for k, v in datos.items() if k not in vinculados}     # viven allá, no se duplican aquí
    actual = RegistroSeccionPaciente.objects.filter(paciente=paciente, seccion_id=item['seccion_id'],
                                                    vigente=True).first()
    calculados = {c['clave'] for c in item.get('campos', []) if c['tipo'] == 'calculado'}
    if not any(k not in calculados for k in datos):
        # Llegó vacía (no se mostró o no se tocó): nunca borra una ficha que tiene datos.
        return
    version = item['version']
    if actual is not None and actual.version_seccion > version:
        # Un borrador anterior solo modifica los campos que conoce su esquema congelado.
        claves = {c['clave'] for c in item['campos']}
        datos = {**{k: v for k, v in actual.datos.items() if k not in claves}, **datos}
        version = actual.version_seccion
    if actual is not None:
        if actual.datos == datos:
            return
        actual.vigente = False
        actual.save(update_fields=['vigente', 'actualizado_en'])
    if datos:
        RegistroSeccionPaciente.objects.create(paciente=paciente, seccion_id=item['seccion_id'],
                                               version_seccion=version, datos=datos, consulta=consulta)


def _guardar(consulta, item, datos):
    datos = _sin_vacios(datos)
    completar = registro.preparar(item['codigo'])
    if completar is not None:
        datos = completar(consulta, datos)
    if item['ambito'] == 'PACIENTE':
        _guardar_paciente(consulta, item, datos)
        # también queda una copia en la consulta: así se sabe cómo estaban los antecedentes ese día
    RegistroSeccion.objects.update_or_create(
        consulta=consulta, seccion_id=item['seccion_id'],
        defaults={'datos': datos, 'version_seccion': item['version'], 'tenant': consulta.tenant})
    funcion = registro.al_guardar(item['codigo'])
    if funcion is not None:
        funcion(consulta, datos)


def _bloquear_consulta(consulta):
    from apps.cobros.servicios import bloquear_cuenta

    bloquear_cuenta(consulta.paciente_id)
    return Consulta.objects.select_for_update(no_key=True).get(pk=consulta.pk)


@transaction.atomic
def exonerar_consulta(consulta):
    from apps.agenda.models import Cita
    from apps.cobros.servicios import bloquear_cuenta, validar_exoneracion

    bloquear_cuenta(consulta.paciente_id)
    cita = Cita.objects.select_for_update().filter(paciente_id=consulta.paciente_id, consulta=consulta).first()
    consulta = Consulta.objects.select_for_update(no_key=True).get(pk=consulta.pk)
    if not consulta.editable:
        raise ErrorDeNegocio('La consulta ya está cerrada o anulada.')
    if consulta.exonerada:
        return False
    validar_exoneracion(consulta=consulta, cita=cita)
    if cita is not None:
        cita.exonerada = True
        cita.save(update_fields=['exonerada', 'actualizado_en'])
    consulta.exonerada = True
    consulta.save(update_fields=['exonerada', 'actualizado_en'])
    return True


@transaction.atomic
def guardar_secciones(consulta, datos_por_seccion, *, datos_cirugia=None):
    """datos_por_seccion: {seccion_id: datos_limpios}. Solo en consultas en curso."""
    consulta = _bloquear_consulta(consulta)
    if not consulta.editable:
        raise ErrorDeNegocio('La consulta está cerrada: para corregirla registra una enmienda.')
    # Primero la ficha (ámbito PACIENTE) y después lo de la consulta: así lo que un gancho de la consulta copia a
    # la ficha (p. ej. la FUR del control prenatal) no queda pisado por el valor anterior que traía el formulario.
    orden = sorted(consulta.estructura, key=lambda i: 0 if i['ambito'] == 'PACIENTE' else 1)
    for item in orden:
        if item['seccion_id'] in datos_por_seccion:
            _guardar(consulta, item, datos_por_seccion[item['seccion_id']])
    if datos_cirugia is not None:
        EvaluacionPreoperatoria.objects.update_or_create(
            consulta=consulta, defaults={**datos_cirugia, 'tenant': consulta.tenant})
    consulta.save(update_fields=['actualizado_en'])
    return consulta


def faltantes(consulta):
    """Secciones obligatorias vacías y campos obligatorios sin llenar (impiden cerrar)."""
    datos = datos_guardados(consulta)
    salida = []
    for i in consulta.estructura:
        valores = _sin_vacios(datos.get(i['seccion_id']))
        if i['obligatoria'] and not valores:
            salida.append(i['nombre'])
            continue
        campos = esquemas.requeridos_vacios(i['campos'], valores)
        if campos:
            salida.append(f'{i["nombre"]} ({", ".join(campos)})')
    evaluacion = getattr(consulta, 'preoperatorio', None)
    if evaluacion:
        salida.extend(preoperatorio.faltantes(evaluacion))
        valoracion = preoperatorio.valoracion_actual(evaluacion)
        if valoracion and not valoracion.datos.get('validada'):
            salida.append('Validar la conclusión preoperatoria')
    return salida


@transaction.atomic
def cerrar_consulta(consulta, usuario=None, *, automatico=False):
    consulta = _bloquear_consulta(consulta)
    if not consulta.editable:
        raise ErrorDeNegocio('La consulta ya está cerrada o anulada.')
    pendientes = faltantes(consulta)
    if pendientes:
        raise ErrorDeNegocio('Para cerrar la consulta completa: ' + ', '.join(pendientes) + '.')
    if hasattr(consulta, 'preoperatorio'):
        # El cierre conserva también antecedentes consultados sin editar en este borrador.
        datos = datos_guardados(consulta)
        for item in consulta.estructura:
            if item['ambito'] == 'PACIENTE':
                RegistroSeccion.objects.get_or_create(
                    consulta=consulta, seccion_id=item['seccion_id'],
                    defaults={'datos': datos.get(item['seccion_id'], {}), 'version_seccion': item['version']})
    consulta.estado = Consulta.Estado.CERRADA
    consulta.cerrada_en = timezone.now()
    consulta.cerrada_por = None if automatico else usuario
    consulta.save(update_fields=['estado', 'cerrada_en', 'cerrada_por', 'actualizado_en'])
    return consulta


@transaction.atomic
def anular_consulta(consulta, motivo):
    motivo = (motivo or '').strip()
    if len(motivo) < 5:
        raise ErrorDeNegocio('Indica el motivo de la anulación.')
    from apps.cobros.validez_clinica import exigir_reversion_si_hay_pagos

    consulta = _bloquear_consulta(consulta)
    if consulta.estado == Consulta.Estado.ANULADA:
        raise ErrorDeNegocio('La consulta ya está anulada.')
    exigir_reversion_si_hay_pagos(consulta=consulta)
    consulta.estado = Consulta.Estado.ANULADA
    consulta.motivo_anulacion = motivo[:250]
    consulta.save(update_fields=['estado', 'motivo_anulacion', 'actualizado_en'])
    return consulta


@transaction.atomic
def enmendar(consulta, seccion_id, datos, motivo):
    """Corrige una sección de una consulta cerrada guardando el antes y el después."""
    motivo = (motivo or '').strip()
    if len(motivo) < 5:
        raise ErrorDeNegocio('Indica el motivo de la enmienda.')
    consulta = _bloquear_consulta(consulta)
    if consulta.estado != Consulta.Estado.CERRADA:
        raise ErrorDeNegocio('Solo se enmiendan consultas cerradas; las que están en curso se editan.')
    item = next((i for i in consulta.estructura if i['seccion_id'] == seccion_id), None)
    if item is None:
        raise ErrorDeNegocio('Esa sección no es parte de la consulta.')
    antes = datos_guardados(consulta).get(seccion_id, {})
    despues = _sin_vacios(datos)
    if antes == despues:
        raise ErrorDeNegocio('No hay cambios que registrar.')
    Enmienda.objects.create(consulta=consulta, seccion_id=seccion_id, motivo=motivo[:300], antes=antes,
                            despues=despues)
    _guardar(consulta, item, despues)
    return consulta


def cerrar_vencidas(ahora=None):
    """Cron: cierra las consultas en curso pasado el plazo de edición del consultorio (si están completas)."""
    from apps.core.tenancy import usando_tenant
    from apps.plataforma.models import Tenant
    ahora = ahora or timezone.now()
    cerradas = 0
    for tenant in Tenant.objects.select_related('configuracion'):
        limite = ahora - timedelta(hours=tenant.configuracion.horas_edicion_consulta)
        with usando_tenant(tenant):
            for consulta in Consulta.objects.filter(estado=Consulta.Estado.BORRADOR, fecha_hora__lt=limite):
                if not faltantes(consulta):
                    cerrar_consulta(consulta, automatico=True)
                    cerradas += 1
    return cerradas


# ── Copia a tablas (núcleo) ───────────────────────────────────────────────────

def _decimal(valor):
    return None if valor in (None, '') else Decimal(str(valor))


def _entero(valor):
    return None if valor in (None, '') else int(round(float(valor)))


def sincronizar_signos(consulta, datos):
    item = next((i for i in consulta.estructura if i['codigo'] == 'nucleo.signos_vitales'), None)
    claves = {c['clave'] for c in item['campos']} if item else set()
    antropometria_aparte = item is not None and 'peso_kg' not in claves     # p. ej. pediatría: va en su sección
    if not datos and not antropometria_aparte:
        SignosVitales.objects.filter(consulta=consulta).delete()
        return
    medidas = {} if antropometria_aparte else {
        'peso_kg': _decimal(datos.get('peso_kg')), 'talla_cm': _decimal(datos.get('talla_cm')),
        'imc': _decimal(datos.get('imc'))}
    SignosVitales.objects.update_or_create(consulta=consulta, defaults={
        'tenant': consulta.tenant, 'paciente': consulta.paciente,
        'fecha': timezone.localtime(consulta.fecha_hora).date(), **medidas,
        'pa_sistolica': _entero(datos.get('pa_sistolica')),
        'pa_diastolica': _entero(datos.get('pa_diastolica')), 'fc': _entero(datos.get('fc')),
        'fr': _entero(datos.get('fr')), 'temperatura': _decimal(datos.get('temperatura')),
        'spo2': _entero(datos.get('spo2')), 'glicemia': _entero(datos.get('glicemia')),
        'perimetro_abdominal': _decimal(datos.get('perimetro_abdominal'))})


def completar_diagnosticos(consulta, datos):
    """Códigos en mayúsculas y descripción del catálogo CIE-10 si el médico solo puso el código."""
    filas = datos.get('diagnosticos') or []
    codigos = {(f.get('codigo') or '').strip().upper() for f in filas if f.get('codigo')}
    catalogo = {c.codigo: c.descripcion for c in Cie10.objects.filter(codigo__in=codigos)}
    for f in filas:
        if f.get('codigo'):
            f['codigo'] = f['codigo'].strip().upper()
            if not f.get('descripcion') and f['codigo'] in catalogo:
                f['descripcion'] = catalogo[f['codigo']]
    return datos


def sincronizar_diagnosticos(consulta, datos):
    DiagnosticoConsulta.objects.filter(consulta=consulta).delete()
    filas = datos.get('diagnosticos') or []
    codigos = {(f.get('codigo') or '').strip().upper() for f in filas if f.get('codigo')}
    catalogo = {c.codigo: c for c in Cie10.objects.filter(codigo__in=codigos)}
    for n, f in enumerate(filas):
        codigo = (f.get('codigo') or '').strip().upper()
        descripcion = (f.get('descripcion') or '').strip()
        if codigo and codigo not in catalogo and (len(codigo) > 10 or ' ' in codigo):
            # Texto escrito en la casilla «Código» (no es un código CIE): pasa al diagnóstico, no se pierde
            descripcion = f'{(f.get("codigo") or "").strip()} {descripcion}'.strip()
            codigo = ''
        cie = catalogo.get(codigo)
        descripcion = descripcion or (cie.descripcion if cie else '')
        if not descripcion:
            continue
        DiagnosticoConsulta.objects.create(consulta=consulta, paciente=consulta.paciente, cie10=cie, codigo=codigo,
                                           descripcion=descripcion[:300], certeza=f.get('certeza') or '', orden=n)
    primero = DiagnosticoConsulta.objects.filter(consulta=consulta).order_by('orden').first()
    consulta.diagnostico = str(primero)[:300] if primero else ''
    consulta.save(update_fields=['diagnostico'])


def sincronizar_prescripcion(consulta, datos):
    ItemPrescripcion.objects.filter(consulta=consulta).delete()
    for n, f in enumerate(datos.get('medicamentos') or []):
        if f.get('medicamento'):
            ItemPrescripcion.objects.create(
                consulta=consulta, paciente=consulta.paciente, medicamento=f['medicamento'][:200], orden=n,
                **{c: (f.get(c) or '')[:100] for c in ('dosis', 'frecuencia', 'duracion')},
                cantidad=(f.get('cantidad') or '')[:60], indicacion=(f.get('indicacion') or '')[:300])


def sincronizar_motivo(consulta, datos):
    consulta.motivo = (datos.get('motivo') or '')[:300]
    consulta.save(update_fields=['motivo'])


registro.registrar_al_guardar('nucleo.signos_vitales', sincronizar_signos)
registro.registrar_preparar('nucleo.diagnosticos', completar_diagnosticos)
registro.registrar_al_guardar('nucleo.diagnosticos', sincronizar_diagnosticos)
registro.registrar_al_guardar('nucleo.prescripcion', sincronizar_prescripcion)
registro.registrar_al_guardar('nucleo.motivo', sincronizar_motivo)


def programar_proximo_control(consulta, datos):
    """«Próximo control» del plan → cita tentativa sin hora en la agenda (de Pediae)."""
    from datetime import date

    from apps.agenda.servicios import programar_control
    texto = (datos or {}).get('proximo_control') or ''
    try:
        fecha = date.fromisoformat(str(texto)[:10]) if texto else None
    except ValueError:
        fecha = None
    programar_control(consulta, fecha)


registro.registrar_al_guardar('nucleo.plan', programar_proximo_control)


def seccion(seccion_id):
    return SeccionClinica.objects.visibles().get(pk=seccion_id)
