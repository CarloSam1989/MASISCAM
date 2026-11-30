"""Pruebas de las mejoras: baja de planos, sin «Unidad», COTIZAR con importe, datos de cotización/factura,
shims dinámicos, cálculos automáticos de calibración e informe final limpio."""
import uuid
from decimal import Decimal
from io import BytesIO

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from . import calibracion_services as cs, flujo_services as s, plano_services as ps, test_plano as qa
from .models import Auditoria, Documento, ParteReferenciaTecnica, PiezaRequerida, ReferenciaTecnica
from .test_oficina_gestion import OficinaFixture, OficinaGestionTests, FLAGS as FLAGS_OF

FLAGS_CAL = dict(FLAGS_OF, DEBUG=False, MASISCAM_CALIBRACION_LOCAL=True, MASISCAM_CIERRE_LOCAL=True)


def texto_pdf(documento):
    from pypdf import PdfReader
    with documento.archivo.open('rb') as f:
        return '\n'.join(p.extract_text() for p in PdfReader(BytesIO(f.read())).pages)


@override_settings(**qa.FLAGS)
class BajaPlanoTests(TestCase):
    def setUp(self):
        qa.fixture(self)

    def mapa(self):
        return ps.guardar_mapa(usuario=self.planta, empresa=self.empresa, referencia_id=self.ref.pk, clave=uuid.uuid4(),
            base_version=self.ref.mapas.count(), posiciones=[dict(parte=self.parte.pk, pagina=1, x='0.5', y='0.4')])

    def eliminar(self, usuario=None, clave=None, ref=None):
        return ps.eliminar_plano(usuario=usuario or self.planta, empresa=self.empresa,
            referencia_id=(ref or self.ref).pk, clave=clave or uuid.uuid4())

    def test_plano_sin_uso_se_elimina_con_partes_marcadores_y_archivo(self):
        self.mapa()
        doc = self.ref.documento
        ruta = doc.archivo.name
        almacenamiento = doc.archivo.storage
        clave = uuid.uuid4()
        with self.captureOnCommitCallbacks(execute=True):
            self.eliminar(clave=clave)
        self.assertFalse(ReferenciaTecnica.objects.filter(pk=self.ref.pk).exists())
        self.assertFalse(ParteReferenciaTecnica.objects.filter(pk=self.parte.pk).exists())
        self.assertFalse(Documento.objects.filter(pk=doc.pk).exists())
        self.assertFalse(almacenamiento.exists(ruta))
        evento = Auditoria.objects.get(accion='BIBLIOTECA_PLANO_ELIMINADO')
        self.assertEqual((evento.usuario_id, evento.detalle['codigo'], evento.detalle['revision']), (self.planta.pk, self.ref.codigo, self.ref.revision))
        self.assertEqual(evento.detalle['marcadores'], 1)
        # Repetir la misma operación (doble clic) no falla ni duplica la auditoría.
        self.eliminar(clave=clave)
        self.assertEqual(Auditoria.objects.filter(accion='BIBLIOTECA_PLANO_ELIMINADO').count(), 1)

    def test_plano_utilizado_en_diagnostico_se_conserva_y_explica_la_dependencia(self):
        pieza = PiezaRequerida.objects.create(diagnostico=self.diag, parte=self.parte, origen='BIBLIOTECA',
            descripcion='Pieza QA', cantidad=1, condicion='QA', accion='EVALUAR')
        self.assertTrue(ps.dependencias_plano(self.ref))
        with self.assertRaisesMessage(ValidationError, self.exp.numero):
            self.eliminar()
        self.assertTrue(ReferenciaTecnica.objects.filter(pk=self.ref.pk).exists())
        self.assertTrue(PiezaRequerida.objects.filter(pk=pieza.pk).exists())
        self.assertFalse(Auditoria.objects.filter(accion='BIBLIOTECA_PLANO_ELIMINADO').exists())

    def test_solo_administrador_y_mismo_tenant(self):
        for user in (self.oficina, self.tecnico):
            with self.assertRaises(PermissionDenied):
                self.eliminar(usuario=user)
        from accounts.models import Empresa
        from .test_tecnica import usuario
        otra = Empresa.objects.create(nombre='Otra empresa QA')
        ajeno = usuario(otra, 'admin-otra-empresa-qa', 'ADMIN')
        with self.assertRaises((ValidationError, PermissionDenied)):
            ps.eliminar_plano(usuario=ajeno, empresa=otra, referencia_id=self.ref.pk, clave=uuid.uuid4())
        self.assertTrue(ReferenciaTecnica.objects.filter(pk=self.ref.pk).exists())

    def test_la_proteccion_general_sigue_activa_fuera_de_la_baja(self):
        from django.db.models import ProtectedError
        with self.assertRaises((PermissionDenied, ProtectedError)):
            ReferenciaTecnica.objects.filter(pk=self.ref.pk).first().delete()
        with transaction.atomic(), self.assertRaises(DatabaseError):
            from django.db import connection
            with connection.cursor() as cur:
                cur.execute('DELETE FROM masiscam_referenciatecnica WHERE id=%s', [self.ref.pk])

    def test_boton_visible_solo_para_administrador_con_confirmacion(self):
        url = reverse('masiscam:biblioteca_referencia', args=[self.ref.pk])
        self.client.force_login(self.planta)
        html = self.client.get(url).content.decode()
        self.assertIn('Eliminar plano', html)
        self.assertIn('confirm(', html)
        self.assertIn(f'revisión {self.ref.revision}', html)
        self.client.force_login(self.oficina)
        self.assertNotIn('Eliminar plano', self.client.get(url).content.decode())
        # La vista elimina, redirige a la biblioteca y no deja el plano.
        self.client.force_login(self.planta)
        r = self.client.post(url, dict(op='eliminar_plano', clave=str(uuid.uuid4())))
        self.assertEqual(r.status_code, 302)
        self.assertFalse(ReferenciaTecnica.objects.filter(pk=self.ref.pk).exists())


@override_settings(**FLAGS_OF)
class CotizacionMejorasTests(OficinaFixture, TestCase):
    _con_conceptos = OficinaGestionTests._con_conceptos

    def test_formulario_sin_unidad_ni_boton_recalcular(self):
        self._con_conceptos(); self.client.force_login(self.oficina)
        html = self.client.get(self.url).content.decode()
        self.assertNotIn('<th scope="col">Unidad</th>', html)
        self.assertNotIn('name="x0_unidad"', html)
        self.assertIn('Número de cotización', html)
        self.assertIn('Fecha de cotización', html)
        self.assertIn('type="date"', html)
        self.assertNotIn('Recalcular', html)

    def test_importe_componente_total_decimal_persistencia_y_factura_opcional(self):
        self._con_conceptos(); self.client.force_login(self.oficina)
        pieza = self.diag.piezas.get()
        ids = [c['id'] for c in self.sol.snapshot['conceptos']]
        detalle = dict(moneda='USD', fecha='2026-11-20', lineas=[dict(concepto=i, precio_unitario='1.10') for i in ids]
            + [dict(tipo='SERVICIO', descripcion='Servicio técnico del componente: X', cantidad='3', unidad='servicio', precio_unitario='10.10',
                justificacion='J', componente=pieza.pk)])
        prop = self.cotizar(archivo=None, cotizacion=detalle)
        cot = prop.snapshot['cotizacion']
        self.assertEqual(cot['fecha'], '2026-11-20')
        self.assertEqual(cot['factura'], dict(numero='', fecha=''))   # la factura es opcional: no bloquea
        cantidades = [Decimal(str(c['cantidad'])) for c in self.sol.snapshot['conceptos']]
        esperado = sum((Decimal('1.10') * q for q in cantidades), Decimal('0')) + Decimal('30.30')
        self.assertEqual(Decimal(cot['total']), esperado)
        self.assertEqual(sum(Decimal(l['total']) for l in cot['lineas']), Decimal(cot['total']))
        # Precios con más de dos decimales o negativos se rechazan en el servidor.
        for malo in ('10.105', '-1', 'NaN'):
            with self.assertRaises(ValidationError):
                self.cotizar(archivo=None, cotizacion=dict(detalle, lineas=[dict(concepto=i, precio_unitario=malo) for i in ids] or [dict(
                    tipo='SERVICIO', descripcion='A', cantidad='1', unidad='servicio', precio_unitario=malo, justificacion='J')]))
        # Fecha de cotización inválida: error.
        with self.assertRaises(ValidationError):
            self.cotizar(archivo=None, cotizacion=dict(detalle, fecha='20/11/2026'))

    def test_numero_y_fecha_obligatorios_en_formulario_y_datos_en_pdf_y_oficina(self):
        from . import operacion_models as o
        self._con_conceptos(); self.client.force_login(self.oficina)
        ids = [c['id'] for c in self.sol.snapshot['conceptos']]
        base = {f'c{i}_precio': '5.00' for i in ids}
        base2 = dict(op='cotizar', **base)
        for faltante in (dict(referencia='', fecha_cotizacion='2026-11-20'), dict(referencia='COT-9', fecha_cotizacion='')):
            r = self.client.post(self.url, dict(base2, clave=uuid.uuid4(), **faltante))
            self.assertEqual(r.status_code, 400)
        self.assertFalse(o.PropuestaComercial.objects.filter(expediente=self.exp).exists())
        # Factura con solo número (sin fecha) o vacía: se acepta.
        r = self.client.post(self.url, dict(base2, clave=uuid.uuid4(), referencia='COT-9', fecha_cotizacion='2026-11-20', factura_numero='001-001-000000123'))
        self.assertEqual(r.status_code, 302, r.content.decode()[:500] if r.status_code != 302 else '')
        prop = o.PropuestaComercial.objects.get(expediente=self.exp)
        self.assertEqual(prop.snapshot['cotizacion']['factura']['numero'], '001-001-000000123')
        pdf = texto_pdf(prop.evidencias.filter(documento__tipo_mime='application/pdf').first().documento)
        for esperado in ('COT-9', '20/11/2026', '001-001-000000123'):
            self.assertIn(esperado, pdf)
        self.assertNotIn('Unidad', pdf)
        # OFICINA ve número, fecha y factura al reabrir la cotización, y el formulario conserva lo registrado.
        r = self.client.get(self.url)
        html = r.content.decode()
        self.assertIn('COT-9', html)
        self.assertIn('2026-11-20', html)
        self.assertIn('001-001-000000123', html)
        form = r.context['forms']['cotizar']
        self.assertEqual(form.initial['fecha_cotizacion'], '2026-11-20')


class HastaHojaMixin:
    _con_conceptos = OficinaGestionTests._con_conceptos
    _png = OficinaGestionTests._png

    def listo_para_hoja(self):
        """Cotización aprobada y mantenimiento finalizado: la hoja de calibración queda disponible."""
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.utils import timezone
        self._con_conceptos(); ids = [x['id'] for x in self.sol.snapshot['conceptos']]
        pieza = self.diag.piezas.get()
        prop = self.cotizar(archivo=None, cotizacion=dict(moneda='USD', lineas=[dict(concepto=i, precio_unitario=p) for i, p in zip(ids, ('100.00', '250.00', '4.00'))]))
        s.revisar_expediente(usuario=self.admin, empresa=self.empresa, expediente_id=self.exp.pk, diagnostico_id=prop.diagnostico_id,
            propuesta_id=prop.pk, decision='APROBADO', clave=uuid.uuid4())
        self.client.force_login(self.taller)
        url = reverse('masiscam:operacion_operar', args=[self.exp.pk, 'mantenimiento'])
        r = self.client.post(url, dict(inicio=timezone.now().isoformat(), componentes=[str(pieza.pk)], observaciones='Desarmado y montaje',
            resultado='Mantenido', clave=uuid.uuid4(), accion='finalizar',
            fotografias=[SimpleUploadedFile('m.png', self._png('red'), content_type='image/png')]))
        assert r.status_code == 302, r.content.decode()[:500]


@override_settings(**FLAGS_CAL)
class CalibracionCalculosTests(HastaHojaMixin, OficinaFixture, TestCase):
    def test_calculos_decimal_sin_flotantes_ni_ceros_inventados(self):
        c = cs.calcular_hoja({'BACKLASH': '0.1', 'TOLERANCIA': '0.2', '_shims': [dict(posicion='A', espesor='0.1'), dict(posicion='B', espesor='0.2')]}, [])
        self.assertEqual(c['cal_total'], Decimal('0.3'))   # 0.1 + 0.2 exacto
        self.assertEqual(c['total_shims'], Decimal('0.3'))
        self.assertIsNone(c['minimo']); self.assertIsNone(c['maximo'])   # sin mediciones: pendiente, no cero
        c = cs.calcular_hoja({}, [None, Decimal('0.12'), '', Decimal('-0.5'), Decimal('0.30'), None])
        self.assertEqual((c['minimo'], c['maximo']), (Decimal('-0.5'), Decimal('0.30')))
        self.assertIsNone(c['cal_total']); self.assertIsNone(c['total_shims'])
        self.assertEqual(cs.calcular_hoja({'BACKLASH': '0.12'}, [])['cal_total'], None)   # falta la tolerancia

    def test_validacion_de_shims_en_servidor(self):
        validos = cs._parametros_hoja({'_shims': [dict(posicion='', espesor='0.5'), dict(posicion='', espesor=''), dict(posicion='Lateral', espesor='1')],
            'BACKLASH': '0.12', 'TOLERANCIA': '0.05', 'CAL-TOTAL': '999'})
        self.assertEqual([x['posicion'] for x in validos['_shims']], ['Shim 1', 'Lateral'])   # la fila vacía se descarta
        self.assertEqual(validos['_total_shims'], '1.5')
        self.assertEqual(validos['CAL-TOTAL'], '0.17')   # el servidor no confía en el valor enviado por el navegador
        for malo in ([dict(posicion='A', espesor='-1')], [dict(posicion='A', espesor='')], [dict(posicion='A', espesor='x')], [dict(posicion='A', espesor='1')] * 31, 'texto'):
            with self.assertRaises(ValidationError):
                cs._parametros_hoja({'_shims': malo})
        uno = cs._parametros_hoja({'_shims': [dict(posicion='Único', espesor='0.25')]})
        self.assertEqual(uno['_total_shims'], '0.25')
        cinco = cs._parametros_hoja({'_shims': [dict(posicion=f'S{i}', espesor='0.1') for i in range(5)]})
        self.assertEqual(cinco['_total_shims'], '0.5')

    def test_hoja_con_shims_variables_calculos_servidor_y_pdf(self):
        self.listo_para_hoja()
        cal = self.hoja_generada(shim_posicion=['Vertical superior', 'Vertical inferior', 'Horizontal', 'Extra'],
            shim_espesor=['0.50', '0.55', '0.60', '0.10'])
        p = cal.parametros
        self.assertEqual(len(p['_shims']), 4)
        self.assertEqual(p['_total_shims'], '1.75')
        self.assertEqual(p['CAL-TOTAL'], '0.17')                    # backlash 0.12 + tolerancia 0.05
        medidas = sorted(m.valor for m in cal.mediciones.all())
        self.assertEqual(len(medidas), 16)
        self.assertEqual((Decimal(p['MINIMO']), Decimal(p['MAXIMO'])), (medidas[0], medidas[-1]))
        self.assertEqual(Decimal(p['MINIMO']), Decimal('0.10')); self.assertEqual(Decimal(p['MAXIMO']), Decimal('0.25'))
        hoja = cs.snapshot(cal)
        self.assertEqual(hoja['total_shims'], '1.75')
        self.assertEqual([x['posicion'] for x in hoja['shims']][-1], 'Extra')
        pdf = texto_pdf(cal.emisiones.get().documento)
        for esperado in ('Total de shims', '1.75', 'Extra', 'Total de calibración', '0.17', 'cálculos aritméticos'):
            self.assertIn(esperado, pdf)
        self.assertNotIn('Fabricante', pdf)

    def test_formulario_de_hoja_muestra_shims_dinamicos_y_calculos(self):
        self.listo_para_hoja()
        from . import calibracion_services as c
        hoja = c.iniciar_hoja(usuario=self.taller, empresa=self.empresa, expediente_id=self.exp.pk, clave=uuid.uuid4())
        self.client.force_login(self.taller)
        html = self.client.get(reverse('masiscam:calibracion_revision', args=[hoja.pk])).content.decode()
        for esperado in ('data-shim-agregar', 'data-shim-quitar', 'Total de shims', 'Total de calibración', 'data-minimo', 'data-maximo', 'Pendiente'):
            self.assertIn(esperado, html)
        for ausente in ('id_param_0"', 'id_param_5"', 'id_param_6"', 'id_param_7"'):   # shims fijos, total, mínimo y máximo ya no se escriben
            self.assertNotIn(ausente, html)
        # Mínimo y máximo nunca quedan en cero cuando no hay mediciones.
        self.assertNotIn('data-minimo aria-live="polite">0', html)


@override_settings(**FLAGS_CAL)
class InformeFinalLimpioTests(HastaHojaMixin, OficinaFixture, TestCase):
    def test_informe_final_v2_sin_fabricante_ni_avisos_internos(self):
        from .cierre_pdf_v2 import ETIQUETAS  # noqa: F401 (el módulo debe cargar)
        self.listo_para_hoja()
        from .models import InformeFinal
        self.hoja_generada()
        informe = InformeFinal.objects.filter(expediente=self.exp).order_by('-version').first()
        self.assertIsNotNone(informe)
        pdf = texto_pdf(informe.documento)
        for prohibido in ('Fabricante', 'Contenido congelado', 'DEMOSTRATIVO', 'Unidad pendiente', 'no requiere aprobación de ADMINISTRADOR'):
            self.assertNotIn(prohibido, pdf)
        for obligatorio in ('INFORME FINAL DE MANTENIMIENTO', 'Hoja de calibración', 'Total de shims'):
            self.assertIn(obligatorio, pdf)
        self.assertIn('ni afirman conformidad técnica', pdf.replace('\n', ' '))   # aclaración jurídica conservada, una sola vez
        self.assertEqual(pdf.replace('\n', ' ').count('ni afirman conformidad técnica'), 1)
