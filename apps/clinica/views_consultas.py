"""Consulta clínica: abrir, llenar con la plantilla, cerrar, enmendar, anular, imprimir y adjuntos (Fase 07)."""
from datetime import date
from uuid import UUID, uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html_join
from django.views.decorators.http import require_POST

from apps.configuracion.models import Lugar
from apps.core import auditoria
from apps.core.excepciones import ErrorDeNegocio
from apps.core.permisos import es_soporte, puede_usar_preoperatorio, requiere
from apps.dictado.views import vincular as vincular_dictado
from apps.pacientes.models import Paciente, normalizar_texto

from . import consultas as srv
from . import observaciones, preoperatorio, registro
from .escalas_preoperatorias import para_historia
from .estudios import catalogo_activo
from .formularios import FormularioSeccion
from .models import Adjunto, Cie10, Consulta, PlantillaHistoria

MAX_ADJUNTO = 10 * 1024 * 1024


def _consulta_visible(request, pk):
    consulta = get_object_or_404(Consulta.objects.select_related(
        'paciente', 'profesional__membresia__usuario', 'especialidad', 'tenant__configuracion', 'lugar',
        'preoperatorio'), pk=pk)
    if not srv.puede_ver(request.membresia, consulta):
        auditoria.registrar(request, 'EXCEPCION', consulta, paciente_id=consulta.paciente_id,
                            detalle='Intento de ver una consulta sin permiso')
        raise PermissionDenied
    if hasattr(consulta, 'preoperatorio'):
        from apps.pacientes.selectors import puede_ver_paciente
        if not puede_ver_paciente(request.membresia, consulta.paciente):
            raise PermissionDenied
    return consulta


def _formularios(consulta, data=None):
    guardados = srv.datos_guardados(consulta)
    contexto = srv.contexto_calculo(consulta)
    formularios = []
    for item in consulta.estructura:
        valores = guardados.get(item['seccion_id'])
        if valores is None and item['ambito'] != 'PACIENTE' and registro.inicial(item['codigo']):
            valores = registro.inicial(item['codigo'])(consulta)
        form = FormularioSeccion(item['campos'], data, initial=valores or {},
                                 prefix=f's{item["seccion_id"]}', contexto=contexto, exigir_requeridos=False)
        formularios.append((item, form))
    return formularios


def _datos_secciones(formularios, datos, *, parcial=False):
    secciones = {}
    for item, form in formularios:
        enviada = any(campo.html_name in datos for campo in form)
        if parcial and not enviada:
            continue
        limpios = form.datos_limpios.copy()
        if item['ambito'] == 'PACIENTE' and enviada:
            # Una consulta enviada desde un formulario anterior puede omitir un campo de texto recién agregado.
            for campo in item['campos']:
                clave = campo['clave']
                if campo['tipo'] == 'texto_largo' and clave in form.guardados and form.add_prefix(clave) not in datos:
                    limpios[clave] = form.guardados[clave]
        secciones[item['seccion_id']] = limpios
    return secciones


def _aviso_control(request, consulta, desde):
    """Avisa si al guardar se creó o movió la cita tentativa del próximo control."""
    from apps.agenda.models import Cita
    cita = Cita.objects.filter(consulta_origen=consulta, actualizado_en__gte=desde).order_by('-actualizado_en').first()
    if cita is not None:
        messages.info(request, f'Próximo control: cita tentativa (sin hora) el {cita.fecha:%d/%m/%Y}. '
                               'La asistente le asigna la hora desde la agenda.')


def _inicio(texto):
    """Hora en que el médico abrió el formulario (la manda el navegador); se acepta si es de las últimas 72 h."""
    from datetime import datetime, timedelta

    from django.utils import timezone
    try:
        momento = datetime.fromisoformat((texto or '').replace('Z', '+00:00'))
    except ValueError:
        return None
    if timezone.is_naive(momento):
        momento = timezone.make_aware(momento)
    ahora = timezone.now()
    return momento if ahora - timedelta(hours=72) <= momento <= ahora + timedelta(minutes=10) else None


def _volver_al_inicio(request, consulta):
    messages.info(request, 'Este inicio ya tiene una consulta. Revisa lo guardado antes de continuar.')
    ruta = 'clinica:consulta_editar' if request.method == 'POST' and consulta.editable else 'clinica:consulta'
    return redirect(ruta, pk=consulta.pk)


@login_required
@requiere('consultas.crear')
def nueva(request, paciente_pk, *, es_preoperatoria=False):
    """
    GET: formulario completo de una consulta nueva (aún no existe; se puede llenar sin conexión).
    POST con `completa`: crea la consulta con todo lo llenado. POST sin `completa` (compatibilidad):
    abre la consulta en curso y lleva a editarla.
    """
    from apps.agenda.models import Cita
    from apps.agenda.servicios import citas_para_iniciar
    from apps.pacientes.selectors import puede_ver_paciente
    paciente = get_object_or_404(Paciente.objects.all(), pk=paciente_pk)
    if not puede_ver_paciente(request.membresia, paciente):
        raise PermissionDenied
    perfil = request.membresia.perfil_activo
    datos = request.POST if request.method == 'POST' else request.GET
    independiente = datos.get('independiente') == '1'
    cita_id = datos.get('cita')
    intento = datos.get('intento', '')
    form_cirugia = None
    if es_preoperatoria:
        if not puede_usar_preoperatorio(request.membresia):
            raise PermissionDenied
        if not paciente.activo or cita_id:
            raise Http404
        if request.method == 'POST' and not datos.get('completa'):
            return HttpResponse('Envía el formulario de evaluación completo.', status=400)
        independiente = True
        form_cirugia = preoperatorio.CirugiaForm(
            request.POST if request.method == 'POST' else None, prefix='cirugia')
    inicio_independiente = None
    cita = None
    if request.method == 'POST' and any(
        k in request.GET and request.GET[k] != datos.get(k) for k in ('cita', 'independiente')
    ):
        return HttpResponse('El inicio cambió. Revisa la ficha antes de continuar.', status=409)
    if cita_id:
        if independiente or intento or not cita_id.isdigit():
            raise Http404
        cita = get_object_or_404(Cita.objects.select_related('tipo__plantilla', 'lugar'),
                                 pk=cita_id, paciente=paciente, profesional=perfil, especialidad=perfil.especialidad)
        if cita.consulta_id:
            previa = get_object_or_404(Consulta.objects.all(), pk=cita.consulta_id, paciente=paciente,
                                       profesional=perfil, especialidad=cita.especialidad_id)
            return _volver_al_inicio(request, previa)
        if not cita.activa:
            return HttpResponse('Esta cita ya no está disponible para iniciar una consulta.', status=409)
    else:
        firma = signing.Signer(salt=f'clinica.inicio.{request.tenant.pk}.{request.user.pk}.{perfil.pk}.'
                                    f'{perfil.especialidad_id}.{paciente.pk}'
                                    + ('.preoperatorio' if es_preoperatoria else ''))
        if request.method == 'POST':
            if not independiente:
                return HttpResponse('Elige la cita o inicia una consulta independiente desde la ficha.', status=409)
            try:
                inicio_independiente = UUID(firma.unsign(intento))
            except (signing.BadSignature, ValueError):
                return HttpResponse('No se pudo verificar este inicio. Revisa la ficha antes de continuar.', status=409)
            previa = Consulta.objects.filter(paciente=paciente, profesional=perfil,
                                             inicio_independiente=inicio_independiente).first()
            if previa is not None:
                return _volver_al_inicio(request, previa)
        else:
            if not independiente and citas_para_iniciar(paciente, perfil).exists():
                messages.info(request, 'Elige la cita que deseas atender en la ficha.')
                return redirect('pacientes:detalle', pk=paciente.pk)
            independiente = True
            intento = firma.sign(str(uuid4()))
    plantilla = None
    plantillas = PlantillaHistoria.objects.filter(Q(profesional__isnull=True) | Q(profesional=perfil),
                                                 especialidad=perfil.especialidad, activa=True)
    if not es_preoperatoria and (datos.get('plantilla') or '').isdigit():
        plantilla = get_object_or_404(plantillas, pk=datos['plantilla'])
    elif cita is not None and cita.tipo_id and cita.tipo.plantilla_id:
        plantilla = plantillas.filter(pk=cita.tipo.plantilla_id).first()
    if es_preoperatoria:
        lugar, tipo = None, Consulta.Tipo.OTRA
    else:
        lugar = Lugar.objects.filter(pk=datos.get('lugar') or 0).first() or (cita.lugar if cita else None)
        tipo = datos.get('tipo') if datos.get('tipo') in Consulta.Tipo.values else (
            cita.tipo.tipo_consulta if cita is not None and cita.tipo_id else Consulta.Tipo.PRIMERA)

    exonerar = request.method == 'POST' and not es_preoperatoria and datos.get('exonerar') == 'on'
    servicios_consulta, servicios_elegidos, error_servicios = [], [], ''
    if cita is None and not es_preoperatoria:
        from apps.agenda.servicios_previstos import catalogo
        disponibles = list(catalogo(especialidad_id=perfil.especialidad_id).order_by('nombre'))
        mapa = {servicio.pk: servicio for servicio in disponibles}
        ids = set()
        if not exonerar:
            try:
                ids = {int(pk) for pk in datos.getlist('servicios')}
            except (TypeError, ValueError):
                error_servicios = 'Revisa los servicios seleccionados.'
            if ids - mapa.keys():
                error_servicios = 'Hay servicios no disponibles para la especialidad de este profesional.'
            servicios_elegidos = [mapa[pk] for pk in sorted(ids) if pk in mapa]
        servicios_consulta = [{'servicio': servicio, 'marcado': servicio.pk in ids}
                             for servicio in disponibles]

    if request.method == 'POST' and not request.POST.get('completa'):
        try:
            consulta, creada = srv.iniciar_consulta(paciente=paciente, profesional=perfil, plantilla=plantilla,
                                                    tipo=tipo, lugar=lugar, cita=cita,
                                                    inicio_independiente=inicio_independiente, exonerada=exonerar)
        except ErrorDeNegocio as e:
            messages.warning(request, str(e))
            return redirect('pacientes:detalle', pk=paciente.pk)
        if not creada:
            return _volver_al_inicio(request, consulta)
        auditoria.registrar(request, 'CREAR', consulta, paciente_id=paciente.pk,
                            detalle='Atención exonerada' if consulta.exonerada else '')
        return redirect('clinica:consulta_editar', pk=consulta.pk)

    try:
        consulta = srv.consulta_nueva(paciente=paciente, profesional=perfil, plantilla=plantilla,
                                      tipo=tipo, lugar=lugar, es_preoperatoria=es_preoperatoria)
    except ErrorDeNegocio as e:
        if not es_preoperatoria:
            raise
        messages.warning(request, str(e))
        return redirect('pacientes:detalle', pk=paciente.pk)
    formularios = _formularios(consulta, request.POST if request.method == 'POST' else None)
    if request.method == 'POST':
        cirugia_valida = form_cirugia is None or form_cirugia.is_valid()
        if all(f.is_valid() for _, f in formularios) and cirugia_valida and not error_servicios:
            accion = request.POST.get('accion')
            desde = timezone.now()
            try:
                with transaction.atomic():
                    creada, es_nueva = srv.iniciar_consulta_completa(
                        paciente=paciente, profesional=perfil, plantilla=consulta.plantilla, tipo=tipo, lugar=lugar,
                        datos_por_seccion=_datos_secciones(formularios, datos, parcial=es_preoperatoria),
                        cita=cita, inicio_independiente=inicio_independiente, fecha_hora=_inicio(request.POST.get('inicio')),
                        cerrar=accion == 'cerrar', usuario=request.user,
                        datos_cirugia=form_cirugia.cleaned_data if form_cirugia is not None else None,
                        exonerada=exonerar)
                    if not es_nueva:
                        return _volver_al_inicio(request, creada)
                    if cita is None and servicios_elegidos:
                        from apps.cobros.models import Servicio
                        from apps.cobros.servicios import crear_cargo
                        for seleccionado in servicios_elegidos:
                            servicio = (Servicio.objects.select_for_update()
                                        .filter(pk=seleccionado.pk, activo=True)
                                        .filter(Q(especialidad__isnull=True) |
                                                Q(especialidad_id=perfil.especialidad_id)).first())
                            if servicio is None:
                                raise ErrorDeNegocio('El catálogo de servicios cambió. Revisa la selección.')
                            if not creada.cargos.filter(servicio=servicio).exists():
                                crear_cargo(paciente=paciente, consulta=creada, profesional=perfil,
                                           servicio=servicio, descripcion=servicio.nombre,
                                           precio_usd=servicio.precio_usd)
                    observaciones.guardar(creada, request.POST)
                    auditoria.registrar(request, 'CREAR', creada, paciente_id=paciente.pk,
                                        detalle='Atención exonerada' if creada.exonerada else '')
                    vincular_dictado(request, creada)
            except ErrorDeNegocio as e:
                messages.warning(request, str(e))
                return redirect('pacientes:detalle', pk=paciente.pk)
            _aviso_control(request, creada, desde)
            if creada.estado == Consulta.Estado.CERRADA:
                messages.success(request, 'Consulta guardada y cerrada.')
                return redirect('clinica:consulta', pk=creada.pk)
            if accion == 'cerrar':
                messages.warning(request, 'Guardada, pero no se cerró. Falta: ' + ', '.join(srv.faltantes(creada)))
            else:
                messages.success(request, 'Consulta guardada.')
            if es_preoperatoria and accion == 'valorar':
                return redirect('clinica:preoperatorio_valorar', pk=creada.pk)
            return redirect('clinica:consulta_editar', pk=creada.pk)
        messages.error(request, error_servicios or 'Revisa los campos marcados en rojo; no se guardó nada.')
    from .selectors import consultas_visibles
    return render(request, 'clinica/consulta_form.html', {
        'titulo': f'{"Evaluación preoperatoria" if es_preoperatoria else "Nueva consulta"} · {paciente}',
        'consulta': consulta, 'formularios': formularios, 'nueva': True, 'form_cirugia': form_cirugia,
        'cita': cita, 'independiente': independiente, 'intento': intento,
        'servicios_consulta': servicios_consulta, 'error_servicios': error_servicios,
        'puede_exonerar': not es_preoperatoria, 'exonerar': exonerar,
        'catalogo_ordenes': list(catalogo_activo()) if any(
            item['codigo'] == 'nucleo.ordenes' for item in consulta.estructura) else [],
        'previas': consultas_visibles(request, paciente)[:5],
        'observaciones': observaciones.para(request.membresia, paciente, consulta),
        'obs_texto': request.POST.get('observacion_importante', '') if request.method == 'POST' else '',
        'obs_fija': request.POST.get('observacion_fija') == 'on' if request.method == 'POST' else False,
        'accesos': registro.accesos_consulta(consulta.especialidad.codigo, paciente),
        'dictado': _dictado(request),
        'antecedentes': getattr(paciente, 'antecedentes', None), 'faltan': [], **_glosario(request, paciente)})


@login_required
@requiere('historia.ver')
def editar(request, pk):
    consulta = _consulta_visible(request, pk)
    evaluacion = getattr(consulta, 'preoperatorio', None)
    if not srv.puede_editar(request.membresia, consulta):
        return redirect('clinica:consulta', pk=pk)
    datos = request.POST if request.method == 'POST' else None
    formularios = _formularios(consulta, datos)
    form_cirugia = preoperatorio.CirugiaForm(datos, instance=evaluacion, prefix='cirugia') if evaluacion else None
    puede_exonerar = not evaluacion and not es_soporte(request.membresia)
    exonerar = puede_exonerar and datos is not None and datos.get('exonerar') == 'on'
    if request.method == 'POST':
        cirugia_valida = form_cirugia is None or form_cirugia.is_valid()
        if all(f.is_valid() for _, f in formularios) and cirugia_valida:
            desde = timezone.now()
            try:
                with transaction.atomic():
                    exonerada = exonerar and srv.exonerar_consulta(consulta)
                    srv.guardar_secciones(consulta, _datos_secciones(formularios, datos, parcial=bool(evaluacion)),
                                          datos_cirugia=form_cirugia.cleaned_data if form_cirugia is not None else None)
                    if exonerada:
                        auditoria.registrar(request, 'EDITAR', consulta, paciente_id=consulta.paciente_id,
                                            detalle='Atención exonerada')
            except ErrorDeNegocio as e:
                if not evaluacion and not exonerar:
                    raise
                messages.warning(request, str(e))
                if evaluacion:
                    return redirect('clinica:consulta', pk=pk)
            else:
                observaciones.guardar(consulta, request.POST)
                auditoria.registrar(request, 'EDITAR', consulta, paciente_id=consulta.paciente_id)
                vincular_dictado(request, consulta)
                _aviso_control(request, consulta, desde)
                if request.POST.get('accion') == 'cerrar':
                    try:
                        srv.cerrar_consulta(consulta, request.user)
                    except ErrorDeNegocio as e:
                        messages.warning(request, f'Guardada, pero no se cerró. {e}')
                        return redirect('clinica:consulta_editar', pk=pk)
                    auditoria.registrar(request, 'CERRAR', consulta, paciente_id=consulta.paciente_id)
                    messages.success(request, 'Consulta cerrada.')
                    return redirect('clinica:consulta', pk=pk)
                messages.success(request, 'Consulta guardada.')
                if evaluacion and request.POST.get('accion') == 'valorar':
                    return redirect('clinica:preoperatorio_valorar', pk=pk)
                return redirect('clinica:consulta_editar', pk=pk)
        else:
            messages.error(request, 'Revisa los campos marcados en rojo; no se guardó nada.')
    from .selectors import consultas_visibles
    previas = [c for c in consultas_visibles(request, consulta.paciente) if c.pk != consulta.pk][:5]
    antecedentes = getattr(consulta.paciente, 'antecedentes', None)
    return render(request, 'clinica/consulta_form.html', {
        'titulo': f'Consulta · {consulta.paciente}', 'consulta': consulta, 'formularios': formularios,
        'previas': previas, 'antecedentes': antecedentes, 'faltan': srv.faltantes(consulta),
        'form_cirugia': form_cirugia,
        'puede_exonerar': puede_exonerar, 'exonerar': exonerar,
        'catalogo_ordenes': list(catalogo_activo()) if any(
            item['codigo'] == 'nucleo.ordenes' for item in consulta.estructura) else [],
        'observaciones': observaciones.para(request.membresia, consulta.paciente, consulta),
        'obs_texto': request.POST.get('observacion_importante', '') if request.method == 'POST'
        else consulta.observacion_importante,
        'obs_fija': request.POST.get('observacion_fija') == 'on' if request.method == 'POST'
        else consulta.observacion_fija,
        'accesos': registro.accesos_consulta(consulta.especialidad.codigo, consulta.paciente),
        'dictado': _dictado(request),
        **_glosario(request, consulta.paciente)})


def _es_autor(request, consulta):
    """Quien atendió la consulta (o el soporte de Ordo Salud, ADR-057) puede enmendarla o anularla."""
    if es_soporte(request.membresia):
        return True
    perfil = request.membresia.perfil_activo
    return perfil is not None and consulta.profesional_id == perfil.pk


@login_required
@requiere('historia.ver')
def detalle(request, pk):
    consulta = _consulta_visible(request, pk)
    auditoria.registrar(request, 'VER', consulta, paciente_id=consulta.paciente_id)
    lectura = srv.lectura(consulta)
    con_datos = {item['seccion_id'] for item, _ in lectura}
    evaluacion = getattr(consulta, 'preoperatorio', None)
    es_autor = _es_autor(request, consulta)
    datos_preoperatorios = {}
    if evaluacion:
        valoracion = preoperatorio.valoracion_actual(evaluacion)
        puede_valorar = preoperatorio.puede_valorar(request.membresia, consulta)
        estudios = []
        if valoracion:
            visibles = set(preoperatorio.adjuntos_visibles(consulta, request.membresia).values_list('pk', flat=True))
            estudios = [(e, [a for a in e.adjuntos.all() if a.pk in visibles])
                        for e in valoracion.estudios.prefetch_related('adjuntos')]
        fecha_mets = valoracion.datos.get('mets_fecha') if valoracion else None
        datos_preoperatorios = {
            'fecha_mets': date.fromisoformat(fecha_mets) if fecha_mets else None, 'valoracion': valoracion, 'estudios_preoperatorios': estudios, 'puede_valorar': puede_valorar,
            'puede_emitir_preoperatorio': puede_valorar and consulta.estado == Consulta.Estado.CERRADA
            and valoracion and valoracion.datos.get('validada'),
            'estado_mets': dict(preoperatorio.ESTADOS_METS).get(valoracion.datos.get('mets_estado')) if valoracion else '',
            'informes_preoperatorios': evaluacion.informes.select_related('documento').defer('pdf_firmado', 'pdf_sin_firma'),
            'escalas_confirmadas': para_historia(consulta, valoracion),
            'enmiendas_preoperatorias': evaluacion.valoraciones.exclude(motivo_enmienda='')
            .select_related('creado_por').defer('datos'),
        }
    return render(request, 'clinica/consulta.html', {
        'titulo': f'Consulta · {consulta.paciente}', 'consulta': consulta, 'lectura': lectura,
        'vacias': [i for i in consulta.estructura if i['seccion_id'] not in con_datos],
        'es_autor': es_autor,
        've_observacion': observaciones.puede_ver(request.membresia) and (
            request.tenant.configuracion.observaciones_visibles == 'TODOS' or _es_autor(request, consulta)),
        'enmiendas': consulta.enmiendas.select_related('seccion', 'creado_por'),
        'evaluacion_preoperatoria': evaluacion,
        'puede_continuar': datos_preoperatorios.get('puede_valorar', es_autor),
        **datos_preoperatorios,
        'adjuntos': consulta.adjuntos.all(), 'notas': consulta.notas_evolucion.select_related('creado_por'),
        'hoy': timezone.localdate()})


@login_required
@requiere('historia.ver')
@require_POST
def observacion_soltar(request, pk):
    """Quita lo «fijo» de una observación importante: deja de recordarse en las próximas consultas."""
    c = get_object_or_404(Consulta.objects.select_related('paciente'), pk=pk)
    consulta = observaciones.soltable(request.membresia, c.paciente, pk)
    if consulta is None:
        raise Http404
    Consulta.objects.filter(pk=pk).update(observacion_fija=False)
    auditoria.registrar(request, 'EDITAR', consulta, paciente_id=consulta.paciente_id,
                        detalle='Observación importante: ya no queda fija')
    messages.success(request, 'La observación ya no queda fija.')
    destino = request.POST.get('volver', '')
    return redirect(destino if destino.startswith('/') and not destino.startswith('//')
                    else reverse('pacientes:detalle', args=[consulta.paciente_id]))


@login_required
@requiere('historia.ver')
def imprimir(request, pk):
    """Historia de la consulta lista para imprimir o guardar como PDF desde el navegador."""
    consulta = _consulta_visible(request, pk)
    auditoria.registrar(request, 'IMPRIMIR', consulta, paciente_id=consulta.paciente_id)
    return render(request, 'clinica/consulta_imprimir.html', {
        'consulta': consulta, 'lectura': srv.lectura(consulta), 'config': request.tenant.configuracion,
        'enmiendas': consulta.enmiendas.select_related('seccion')})


@login_required
@requiere('historia.ver')
def enmendar(request, pk, seccion_id):
    consulta = _consulta_visible(request, pk)
    if not _es_autor(request, consulta) or consulta.estado != Consulta.Estado.CERRADA:
        raise PermissionDenied
    item = next((i for i in consulta.estructura if i['seccion_id'] == seccion_id), None)
    if item is None:
        raise Http404
    form = FormularioSeccion(item['campos'], request.POST or None,
                             initial=srv.datos_guardados(consulta).get(seccion_id) or {},
                             prefix=f's{seccion_id}', contexto=srv.contexto_calculo(consulta))
    if request.method == 'POST' and form.is_valid():
        try:
            srv.enmendar(consulta, seccion_id, form.datos_limpios, request.POST.get('motivo'))
        except ErrorDeNegocio as e:
            messages.error(request, str(e))
        else:
            auditoria.registrar(request, 'ENMENDAR', consulta, paciente_id=consulta.paciente_id,
                                detalle=item['nombre'])
            messages.success(request, 'Enmienda registrada.')
            return redirect('clinica:consulta', pk=pk)
    return render(request, 'clinica/consulta_enmendar.html', {
        'titulo': f'Enmendar · {item["nombre"]}', 'consulta': consulta, 'item': item, 'form': form})


@login_required
@requiere('historia.ver')
@require_POST
def anular(request, pk):
    consulta = _consulta_visible(request, pk)
    if not _es_autor(request, consulta):
        raise PermissionDenied
    try:
        consulta = srv.anular_consulta(consulta, request.POST.get('motivo'))
    except ErrorDeNegocio as e:
        messages.warning(request, str(e))
        return redirect('clinica:consulta', pk=pk)
    auditoria.registrar(request, 'ANULAR', consulta, paciente_id=consulta.paciente_id,
                        detalle=request.POST.get('motivo', ''))
    messages.success(request, 'Consulta anulada. Queda en la historia marcada como anulada.')
    return redirect('pacientes:detalle', pk=consulta.paciente_id)


@login_required
@requiere('historia.ver')
@require_POST
def adjuntar(request, pk):
    consulta = _consulta_visible(request, pk)
    archivo = request.FILES.get('archivo')
    if not archivo:
        messages.error(request, 'Elige un archivo.')
    elif archivo.size > MAX_ADJUNTO:
        messages.error(request, 'El archivo supera 10 MB.')
    else:
        Adjunto.objects.create(paciente=consulta.paciente, consulta=consulta, archivo=archivo,
                               nombre=(request.POST.get('nombre') or archivo.name)[:200],
                               tipo_contenido=getattr(archivo, 'content_type', '')[:100], tamano=archivo.size)
        messages.success(request, 'Archivo adjuntado.')
    return redirect('clinica:consulta', pk=pk)


@login_required
@requiere('historia.ver')
def adjunto(request, pk):
    """Los adjuntos solo se entregan por aquí, con permiso y auditoría (ADR-017)."""
    visibles = Adjunto.objects.filter(paciente__retiro=None, consulta__retiro=None).select_related('consulta')
    a = get_object_or_404(visibles, pk=pk)
    if a.consulta and not srv.puede_ver(request.membresia, a.consulta):
        raise PermissionDenied
    auditoria.registrar(request, 'VER', a, paciente_id=a.paciente_id)
    respuesta = FileResponse(a.archivo.open('rb'), content_type=a.tipo_contenido or 'application/octet-stream',
                             filename=a.nombre)          # inline y con tildes bien codificadas
    respuesta['Cache-Control'] = 'no-store'
    return respuesta


@login_required
@requiere('historia.ver')
def cie10(request):
    """Opciones para el campo de diagnóstico: <option value="J06.9 · Infección…">."""
    q = normalizar_texto(request.GET.get('q', ''))
    opciones = []
    if len(q) >= 2:
        qs = Cie10.objects.all()
        for palabra in q.split():
            qs = qs.filter(busqueda__contains=palabra)
        opciones = qs[:20]
    return HttpResponse(format_html_join('', '<option value="{} · {}"></option>',
                                         ((c.codigo, c.descripcion) for c in opciones)))


@login_required
@requiere('historia.ver')
def ficha_especialidad(request, paciente_pk, codigo):
    """Ficha de la especialidad del paciente (p. ej. ficha pediátrica) fuera de la consulta, como en Pediae."""
    from apps.pacientes.selectors import puede_ver_paciente
    from apps.plataforma.models import Especialidad
    paciente = get_object_or_404(Paciente.objects.all(), pk=paciente_pk)
    if not puede_ver_paciente(request.membresia, paciente):
        raise PermissionDenied
    especialidad = get_object_or_404(Especialidad.objects.filter(activa=True), codigo=codigo)
    items = srv.items_ficha(codigo)
    if not items:
        raise Http404
    puede_editar = request.membresia.perfil_activo is not None or es_soporte(request.membresia)
    guardados = srv.datos_ficha(paciente, items)
    datos = request.POST if request.method == 'POST' and puede_editar else None
    formularios = [(i, FormularioSeccion(i['campos'], datos, initial=guardados.get(i['seccion_id']) or {},
                                         prefix=f's{i["seccion_id"]}', exigir_requeridos=False)) for i in items]
    if datos is not None:
        if all(f.is_valid() for _, f in formularios):
            srv.guardar_ficha(paciente, items, {i['seccion_id']: f.datos_limpios for i, f in formularios})
            auditoria.registrar(request, 'EDITAR', paciente, paciente_id=paciente.pk,
                                detalle=f'Ficha de {especialidad.nombre}')
            messages.success(request, f'Ficha de {especialidad.nombre.lower()} guardada.')
            return redirect('pacientes:detalle', pk=paciente.pk)
        messages.error(request, 'Revisa los campos marcados en rojo; no se guardó nada.')
    else:
        auditoria.registrar(request, 'VER', paciente, paciente_id=paciente.pk, detalle=f'Ficha de {especialidad.nombre}')
    return render(request, 'clinica/ficha_especialidad.html', {
        'titulo': f'Ficha de {especialidad.nombre.lower()} · {paciente}', 'paciente': paciente,
        'especialidad': especialidad, 'formularios': formularios, 'puede_editar': puede_editar})


def _glosario(request, paciente):
    """Medicamentos activos del glosario y edad en meses para la calculadora de dosis del récipe."""
    from apps.core.fechas import edad_meses
    from apps.dictado import indicaciones

    from .views_medicamentos import visibles
    meds = visibles(request).filter(activo=True).order_by('nombre').only('pk', 'nombre', 'presentacion')
    return {'glosario': list(meds),
            'edad_meses': edad_meses(paciente.fecha_nacimiento) if paciente.fecha_nacimiento else '',
            'sugerir_ia': request.membresia.perfil_activo is not None and indicaciones.activo(request.tenant),
            'paciente_glosario': paciente}


@login_required
@requiere('historia.ver')
@require_POST
def calcular(request):
    """Vista previa de los campos calculados de una sección (percentiles, IMC, EG, FPP…) mientras se escribe."""
    from django.http import JsonResponse
    from django.utils.dateparse import parse_date

    from apps.core.fechas import edad_meses

    from . import esquemas
    from .models import SeccionClinica
    prefijo = request.POST.get('_prefijo', '')
    if not (prefijo.startswith('s') and prefijo[1:].isdigit()):
        return JsonResponse({}, status=400)
    seccion = get_object_or_404(SeccionClinica.objects.visibles(), pk=int(prefijo[1:]))
    contexto = {}
    pk = request.POST.get('_paciente')
    if pk and pk.isdigit():
        paciente = get_object_or_404(Paciente.objects.all(), pk=pk)
        fecha = parse_date(request.POST.get('_fecha') or '') or timezone.localdate()
        contexto = {'paciente': paciente, 'sexo': paciente.sexo, 'fecha': fecha,
                    'edad_meses': edad_meses(paciente.fecha_nacimiento, fecha)}
    try:                                    # superficie corporal de la consulta (volúmenes indexados)
        sc = float((request.POST.get('_sc') or '').replace(',', '.').split()[0])
        if 0 < sc < 4:
            contexto['sc'] = sc
    except (ValueError, IndexError):
        pass
    campos = esquemas.campos_efectivos(seccion.esquema)
    form = FormularioSeccion(campos, request.POST, prefix=prefijo, contexto=contexto, exigir_requeridos=False)
    form.is_valid()
    limpios = getattr(form, 'datos_limpios', {}) or {}
    return JsonResponse({c['clave']: esquemas.texto_valor(c, limpios.get(c['clave']))
                         for c in campos if c['tipo'] == 'calculado'})


@login_required
@requiere('consultas.crear')
@require_POST
def nota_evolucion(request, pk):
    """Agrega una nota de evolución con fecha (la consulta puede estar cerrada: no la modifica)."""
    from datetime import date

    from .models import NotaEvolucion
    consulta = _consulta_visible(request, pk)
    texto = (request.POST.get('texto') or '').strip()
    if consulta.estado == Consulta.Estado.ANULADA or not texto:
        messages.error(request, 'Escribe la nota.' if not texto else 'La consulta está anulada.')
        return redirect('clinica:consulta', pk=pk)
    try:
        fecha = date.fromisoformat(request.POST.get('fecha') or '')
    except ValueError:
        fecha = timezone.localdate()
    nota = NotaEvolucion.objects.create(consulta=consulta, paciente=consulta.paciente, fecha=fecha, texto=texto[:2000])
    auditoria.registrar(request, 'CREAR', nota, paciente_id=consulta.paciente_id, detalle='Nota de evolución')
    messages.success(request, 'Nota de evolución agregada.')
    return redirect(f"{reverse('clinica:consulta', args=[pk])}#evolucion")


@login_required
@requiere('consultas.crear')
@require_POST
def nota_evolucion_eliminar(request, pk, nota_pk):
    from .models import NotaEvolucion
    consulta = _consulta_visible(request, pk)
    nota = get_object_or_404(NotaEvolucion.objects.filter(consulta=consulta), pk=nota_pk)
    if nota.creado_por_id != request.user.pk:
        raise PermissionDenied
    auditoria.registrar(request, 'ANULAR', nota, paciente_id=consulta.paciente_id, detalle='Quitó nota de evolución')
    nota.delete()
    messages.success(request, 'Nota eliminada.')
    return redirect(f"{reverse('clinica:consulta', args=[pk])}#evolucion")


def _dictado(request):
    """¿Se muestra «Dictar consulta»? Solo a profesionales y si la plataforma lo activó para el consultorio."""
    from apps.dictado import servicios as dictado
    if request.membresia.perfil_activo is None or not request.tenant.configuracion.dictado_activo:
        return None
    u = dictado.uso(request.tenant)
    u['agotado'] = not dictado.puede_dictar(request.tenant)[0]
    return u
