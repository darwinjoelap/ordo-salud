"""Retiro reversible de fichas y consultas. El contenido clínico nunca se sobrescribe."""
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.agenda.models import Cita
from apps.clinica.consultas import puede_ver
from apps.clinica.models import Consulta
from apps.cobros.models import Cargo
from apps.core import auditoria
from apps.core.excepciones import ErrorDeNegocio
from apps.core.permisos import tiene_permiso
from apps.core.tenancy import tenant_actual

from .models import EntradaPapelera, Paciente
from .selectors import puede_ver_paciente


def _autorizar(request):
    if (not tiene_permiso(request, 'papelera.gestionar') or not request.membresia.activa
            or request.tenant != tenant_actual() or request.membresia.usuario_id != request.user.pk
            or request.membresia.tenant_id != request.tenant.pk):
        raise PermissionDenied


def _visible(request, consulta):
    return (consulta.tenant_id == request.tenant.pk and consulta.profesional.tenant_id == request.tenant.pk
            and consulta.paciente.tenant_id == request.tenant.pk and puede_ver(request.membresia, consulta))


def objetivo(request, tipo, pk, *, bloquear=False):
    _autorizar(request)
    if tipo not in ('consulta', 'paciente'):
        raise Http404
    consultas = Consulta.objects.all()
    paciente_id = get_object_or_404(consultas, pk=pk).paciente_id if tipo == 'consulta' else pk
    if bloquear:
        get_object_or_404(Paciente.con_papelera.select_for_update(), pk=paciente_id)
        consultas = consultas.select_for_update()
    paciente = get_object_or_404(Paciente.objects.all(), pk=paciente_id)
    if not puede_ver_paciente(request.membresia, paciente):
        raise PermissionDenied
    if tipo == 'paciente':
        return paciente, None
    consulta = get_object_or_404(consultas, pk=pk, paciente=paciente)
    if not _visible(request, consulta):
        raise PermissionDenied
    return paciente, consulta


def impedimento(paciente):
    if Consulta.objects.filter(paciente=paciente).exists():
        return 'Quedan consultas asociadas en este consultorio.'
    if Cita.objects.filter(paciente=paciente, estado__in=Cita.ACTIVAS).exists():
        return 'Resuelve primero las citas pendientes.'
    if paciente.pagos.exists() or paciente.cargos.exclude(estado=Cargo.Estado.ANULADO).exists():
        return 'Hay pagos o cargos sin anular. La ficha debe permanecer disponible para la cuenta.'
    return ''


@transaction.atomic
def retirar(*, request, tipo: str, pk: int, motivo: str) -> Paciente:
    paciente, consulta = objetivo(request, tipo, pk, bloquear=True)
    motivo = motivo.strip()
    if not motivo or len(motivo) > 250:
        raise ErrorDeNegocio('Escribe un motivo de hasta 250 caracteres.')
    if not consulta:
        bloqueo = impedimento(paciente)
        if bloqueo:
            raise ErrorDeNegocio(bloqueo)
    objeto = consulta or paciente
    EntradaPapelera.objects.create(autor=request.user, motivo=motivo, **{tipo: objeto})
    auditoria.registrar(request, 'EDITAR', objeto, paciente_id=paciente.pk, detalle='A papelera: ' + motivo)
    return paciente


def disponibles(request, consultas):
    _autorizar(request)
    qs = EntradaPapelera.objects.filter(fecha__gt=timezone.now() - EntradaPapelera.plazo).select_related('autor')
    if not consultas:
        return qs.filter(paciente__tenant=request.tenant).select_related('paciente')
    qs = qs.filter(consulta__tenant=request.tenant, consulta__paciente__tenant=request.tenant).select_related(
        'consulta__paciente', 'consulta__profesional__membresia__usuario', 'consulta__tenant__configuracion')
    return [e for e in qs if _visible(request, e.consulta)]


@transaction.atomic
def restaurar(*, request, pk: int) -> Paciente:
    _autorizar(request)
    candidato = get_object_or_404(EntradaPapelera.objects.all(), pk=pk)
    paciente_id = candidato.paciente_id
    if candidato.consulta_id:
        paciente_id = get_object_or_404(Consulta.con_papelera.all(), pk=candidato.consulta_id).paciente_id
    paciente = get_object_or_404(Paciente.con_papelera.select_for_update(), pk=paciente_id)
    if not puede_ver_paciente(request.membresia, paciente):
        raise PermissionDenied
    entradas = EntradaPapelera.objects.select_for_update()
    entrada = get_object_or_404(entradas, pk=pk)
    pendientes = [(entrada, paciente)]
    if entrada.consulta_id:
        consulta = get_object_or_404(Consulta.con_papelera.select_for_update(),
                                     pk=entrada.consulta_id, paciente=paciente)
        if not _visible(request, consulta):
            raise PermissionDenied
        pendientes = [(entrada, consulta)]
        ficha = entradas.filter(paciente=paciente).first()
        if ficha:
            pendientes.insert(0, (ficha, paciente))
    ahora = timezone.now()
    if any(e.vence <= ahora for e, _ in pendientes):
        raise ErrorDeNegocio('El plazo de recuperación de 30 días ha vencido.')
    for e, objeto in pendientes:
        auditoria.registrar(request, 'EDITAR', objeto, paciente_id=paciente.pk,
                            detalle=f'Restauración desde papelera #{e.pk}')
        e.delete()  # Solo el indicador de retiro, nunca la ficha o la consulta.
    return paciente
