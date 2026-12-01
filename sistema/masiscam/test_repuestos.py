"""Validación explícita de repuestos: componentes para evaluación no son repuestos; las contradicciones nombran las piezas."""
import uuid
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from . import test_taller, tecnica_services as t
from .models import Diagnostico, PiezaRequerida
from . import test_flujo
FLAGS = test_flujo.FLAGS


@override_settings(**FLAGS)
class RepuestosTests(TestCase):
    setUp = test_taller.TallerTests.setUp
    datos = test_taller.TallerTests.datos
    crear = test_taller.TallerTests.crear
    recepcion = test_taller.TallerTests.recepcion
    preparar_solicitud = test_flujo.FlujoTests.preparar_solicitud

    def enviar(self, repuestos, accion=None):
        diag = Diagnostico.objects.get(pk=self.diag.pk)
        if accion: PiezaRequerida.objects.filter(diagnostico=diag).update(accion=accion)
        Diagnostico.objects.filter(pk=diag.pk).update(repuestos=repuestos)
        diag.refresh_from_db()
        return t.enviar_revision(usuario=self.taller, empresa=self.empresa, tipo='DIAGNOSTICO', revision_id=diag.pk,
                                 version=diag.version_edicion, clave=uuid.uuid4())

    def rechazo(self, repuestos, accion=None):
        with self.assertRaises(ValidationError) as ctx: self.enviar(repuestos, accion)
        diag = Diagnostico.objects.get(pk=self.diag.pk)
        self.assertIsNone(diag.enviado_en)   # nada se envió
        return ' '.join(ctx.exception.message_dict['repuestos'])

    def test_sin_repuestos_y_sin_piezas_se_puede_enviar(self):
        self.preparar_solicitud(enviar=False, con_piezas=False)
        self.assertEqual(self.enviar('SIN_REPUESTOS').estado, 'PENDIENTE_APROBACION')

    def test_con_repuestos_requeridos_y_pieza_a_reemplazar_se_envia(self):
        self.preparar_solicitud(enviar=False)
        self.assertEqual(self.enviar('REQUERIDOS', 'REEMPLAZAR').estado, 'PENDIENTE_APROBACION')

    def test_componentes_solo_para_evaluacion_no_son_repuestos(self):
        self.preparar_solicitud(enviar=False)
        antes = PiezaRequerida.objects.filter(diagnostico=self.diag).count()
        self.assertEqual(self.enviar('SIN_REPUESTOS', 'EVALUAR').estado, 'PENDIENTE_APROBACION')   # antes: error de incoherencia
        self.assertEqual(PiezaRequerida.objects.filter(diagnostico=self.diag).count(), antes)   # no se elimina ninguna pieza
        self.assertTrue(PiezaRequerida.objects.get(diagnostico=self.diag).fotografias.exists())   # ni sus fotografías

    def test_contradiccion_sin_repuestos_pero_con_pieza_a_reemplazar_nombra_la_pieza(self):
        self.preparar_solicitud(enviar=False)
        pieza = PiezaRequerida.objects.get(diagnostico=self.diag)
        mensaje = self.rechazo('SIN_REPUESTOS', 'REEMPLAZAR')
        self.assertIn(pieza.numero_parte, mensaje); self.assertIn('no se requieren repuestos', mensaje)
        self.assertEqual(PiezaRequerida.objects.filter(diagnostico=self.diag).count(), 1)   # se conserva

    def test_contradiccion_requeridos_pero_solo_evaluacion_nombra_la_pieza(self):
        self.preparar_solicitud(enviar=False)
        pieza = PiezaRequerida.objects.get(diagnostico=self.diag)
        mensaje = self.rechazo('REQUERIDOS', 'REPARAR')
        self.assertIn(pieza.numero_parte, mensaje); self.assertIn('Reemplazar', mensaje)

    def test_requeridos_sin_piezas_y_opcion_sin_elegir_son_errores_explicitos(self):
        self.preparar_solicitud(enviar=False, con_piezas=False)
        self.assertIn('no hay piezas seleccionadas', self.rechazo('REQUERIDOS'))
        self.assertIn('explícitamente', self.rechazo('PENDIENTE'))
