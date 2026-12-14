from datetime import time, timedelta

from django.utils import timezone

from apps.agenda.models import Cita
from apps.clinica.consultas import abrir_consulta
from apps.clinica.models import Consulta
from apps.cobros.models import Pago
from apps.core.models import Auditoria
from apps.core.permisos import Rol
from apps.equipo.models import Membresia
from apps.pacientes.models import EntradaPapelera, Paciente

from .base import BaseTest, crear_consultorio


class PapeleraTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.m = Membresia.objects.get(usuario=self.titular)
        with self.en_tenant():
            self.p = Paciente.objects.create(nombres='Persona', apellidos='Prueba', sexo='F')
            self.c = abrir_consulta(paciente=self.p, profesional=self.m.perfil)
            Consulta.objects.filter(pk=self.c.pk).update(estado='CERRADA')
        self.ficha = f'/pacientes/{self.p.pk}/'
        self.consulta = f'/pacientes/retirar/consulta/{self.c.pk}/'
        self.paciente = f'/pacientes/retirar/paciente/{self.p.pk}/'
        self.lista = '/pacientes/papelera/'

    def mover(self, url):
        return self.cliente.post(url, {'motivo': 'Registro duplicado'})

    def test_ciclo(self):
        self.assertContains(self.cliente.get(self.ficha), 'Eliminar consulta')
        self.assertContains(self.mover(self.paciente), 'Quedan consultas')
        self.assertContains(self.cliente.get(self.consulta), 'Enviar a la papelera')
        self.assertContains(self.cliente.post(self.consulta, {'motivo': ' '}), 'Escribe un motivo')
        self.assertEqual(self.mover(self.consulta).status_code, 302)
        self.assertEqual(self.mover(self.consulta).status_code, 404)
        self.assertNotContains(self.cliente.get(self.ficha), 'Eliminar consulta')
        self.assertEqual(self.cliente.get(f'/consultas/{self.c.pk}/').status_code, 404)
        self.assertEqual(self.mover(self.paciente).status_code, 302)
        self.assertEqual(self.cliente.get(self.ficha).status_code, 404)
        self.assertContains(self.cliente.get(self.lista), 'Registro duplicado')
        self.assertContains(self.cliente.get(self.lista + '?tipo=consulta'), 'Registro duplicado')
        with self.en_tenant():
            self.assertFalse(Paciente.objects.exists())
            self.assertFalse(Consulta.objects.exists())
            pk = EntradaPapelera.objects.get(consulta=self.c).pk
        url = f'{self.lista}{pk}/restaurar/'
        self.assertEqual(self.cliente.get(url).status_code, 405)
        self.assertEqual(self.cliente.post(url).status_code, 302)
        with self.en_tenant():
            self.assertTrue(Paciente.objects.filter(pk=self.p.pk).exists())
            self.assertEqual(Consulta.objects.get(pk=self.c.pk).estado, 'CERRADA')
            self.assertFalse(EntradaPapelera.objects.exists())
            self.assertEqual(Auditoria.objects.filter(detalle__startswith='Restauración').count(), 2)

    def test_archivo(self):
        self.mover(self.consulta)
        with self.en_tenant():
            e = EntradaPapelera.objects.get()
            EntradaPapelera.objects.update(fecha=timezone.now() - timedelta(days=30))
        self.assertNotContains(self.cliente.get(self.lista + '?tipo=consulta'), 'Registro duplicado')
        self.cliente.post(f'{self.lista}{e.pk}/restaurar/')
        with self.en_tenant():
            self.assertFalse(Consulta.objects.exists())
            self.assertTrue(Consulta.con_papelera.filter(pk=self.c.pk).exists())

    def test_aislamiento(self):
        otro, _ = crear_consultorio('Otra sede', 'otra', usuario='otra')
        cliente = self.entrar(otro, 'otra')
        self.assertEqual(cliente.post(self.consulta, {'motivo': 'Error'}).status_code, 404)
        self.mover(self.consulta)
        with self.en_tenant():
            pk = EntradaPapelera.objects.get().pk
        self.assertEqual(cliente.post(f'{self.lista}{pk}/restaurar/').status_code, 404)
        self.m.rol = Rol.ADMIN
        self.m.save()
        self.assertEqual(self.cliente.get(self.lista).status_code, 403)
        self.assertEqual(self.mover(self.paciente).status_code, 403)

    def test_agenda_y_pagos(self):
        self.mover(self.consulta)
        with self.en_tenant():
            perfil = self.m.perfil
            cita = Cita.objects.create(paciente=self.p, profesional=perfil, especialidad=perfil.especialidad,
                                       fecha=timezone.localdate(), hora_inicio=time(9), hora_fin=time(10))
        self.assertContains(self.mover(self.paciente), 'citas pendientes')
        with self.en_tenant():
            cita.estado = 'CANCELADA'
            cita.save()
            Pago.objects.create(paciente=self.p, fecha=timezone.localdate(), monto=10, monto_usd=10)
        self.assertContains(self.mover(self.paciente), 'pagos')
        with self.en_tenant():
            self.assertEqual(Pago.objects.get().monto, 10)

    def test_consulta_privada_de_otro_profesional_bloquea_ficha(self):
        from apps.equipo import servicios

        otra, _ = servicios.agregar(self.tenant, self.m, 'otra', 'Otra', 'Prueba', Rol.MEDICO,
                                    especialidad=self.m.perfil.especialidad)
        config = self.tenant.configuracion
        config.visibilidad_historia = 'PRIVADA'
        config.save()
        with self.en_tenant():
            ajena = abrir_consulta(paciente=self.p, profesional=otra.perfil)
        self.mover(self.consulta)
        self.assertEqual(self.mover(f'/pacientes/retirar/consulta/{ajena.pk}/').status_code, 403)
        self.assertContains(self.mover(self.paciente), 'Quedan consultas')
        with self.en_tenant():
            self.assertTrue(Consulta.objects.filter(pk=ajena.pk).exists())

    def test_medicion_y_documento_se_ocultan_sin_borrar(self):
        from apps.documentos.models import DocumentoEmitido
        from apps.especialidades.pediatria.documentos import _ultima_medicion
        from apps.especialidades.pediatria.models import MedicionCrecimiento

        with self.en_tenant():
            MedicionCrecimiento.objects.create(paciente=self.p, consulta=self.c, fecha=timezone.localdate())
            DocumentoEmitido.objects.create(paciente=self.p, consulta=self.c, tipo='reposo',
                                            numero='PRUEBA-001', fecha=timezone.localdate())
            self.assertIsNotNone(_ultima_medicion(self.p))
        self.assertContains(self.cliente.get(self.consulta), 'PRUEBA-001')
        self.mover(self.consulta)
        self.assertNotContains(self.cliente.get(self.ficha), 'PRUEBA-001')
        with self.en_tenant():
            self.assertIsNone(_ultima_medicion(self.p))
            self.assertEqual(MedicionCrecimiento.objects.count(), 1)
            self.assertEqual(DocumentoEmitido.objects.count(), 1)
