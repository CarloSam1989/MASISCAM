"""Carga concurrente en PostgreSQL: sin HTTP 500 por deadlock, sin duplicados, aislamiento e integridad. Datos sintéticos."""
import hashlib
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Thread
from unittest import skipUnless

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from accounts.models import Empresa
from . import calibracion_services as c, cierre_services as cierre, tecnica_services as t, test_taller
from .models import Auditoria, Diagnostico, Documento, InformeFinal, MedicionCalibracion, Proyecto
from .test_calibracion import anchor_qa, preparar_calibracion, validar_qa
from .test_cierre import FLAGS as FLAGS_CIERRE, preparar_final
from .test_flujo import FLAGS as FLAGS_FLUJO, FlujoTests
from .test_tecnica import usuario

pg = skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL 16 aislado')
CONTROLADOS = (ValidationError, PermissionDenied)   # rechazos funcionales esperables; cualquier otra excepción es un fallo


def en_paralelo(tareas, trabajadores=10):
    barrera = Barrier(len(tareas), timeout=60)

    def correr(tarea):
        connections.close_all()
        try:
            barrera.wait()
            try:
                return ('ok', tarea())
            except CONTROLADOS as error:
                return ('rechazo', error)
            except Exception as error:
                return ('fallo', error)
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=max(trabajadores, len(tareas))) as pool:
        return [f.result(timeout=300) for f in [pool.submit(correr, tarea) for tarea in tareas]]


def sin_fallos(test, resultados):
    fallos = [r[1] for r in resultados if r[0] == 'fallo']
    test.assertEqual(fallos, [], f'excepciones no controladas (serían HTTP 500): {fallos}')


@pg
@override_settings(**FLAGS_CIERRE)
class CargaFinalTests(TransactionTestCase):
    def setUp(self):
        self.empresa, self.oficina, self.planta, self.tecnico, self.exp, self.p = preparar_final()
        politica = override_settings(MASISCAM_PROTOCOLOS_CALIBRACION_LOCAL=[anchor_qa(self.p)])
        politica.enable()
        self.addCleanup(politica.disable)
        self.url = reverse('masiscam:cierre_detalle', args=[self.exp.pk])

    def cliente(self, user):
        cl = Client(raise_request_exception=False)
        cl.force_login(user)
        return cl

    def test_carga_mixta_http_documentos_y_aislamiento_entre_empresas(self):
        ajena = Empresa.objects.create(nombre='EMPRESA AJENA CARGA')
        intruso = usuario(ajena, 'oficina-ajena-carga', 'OFICINA')
        clave = uuid.uuid4()
        contenido = b'%PDF-1.7 documento concurrente sintetico'

        def post(user, k):
            return lambda: self.cliente(user).post(self.url, dict(op='reservar', clave=str(k), motivo='')).status_code

        def get(user):
            return lambda: self.cliente(user).get(self.url).status_code

        def archivo():
            f = ContentFile(contenido, name='doc-qa.pdf')
            f.content_type = 'application/pdf'
            return t.guardar_archivo(usuario=self.oficina, empresa=self.empresa, proyecto=self.exp.registro.equipo.proyecto,
                                     equipo=self.exp.registro.equipo, archivo=f, categoria='INFORMES').pk
        tareas = ([post(self.oficina, clave)] * 3 + [post(self.oficina, uuid.uuid4()) for _ in range(2)] + [get(self.oficina)] * 2
                  + [post(intruso, uuid.uuid4())] + [archivo] * 3)
        resultados = en_paralelo(tareas)
        sin_fallos(self, resultados)
        estados = [r[1] for r in resultados if r[0] == 'ok' and isinstance(r[1], int)]
        self.assertTrue(estados and all(e < 500 for e in estados), estados)   # ningún HTTP 500
        self.assertEqual(InformeFinal.objects.filter(expediente=self.exp).count(), 1)
        por_clave = Counter(Auditoria.objects.filter(expediente=self.exp, accion='FINAL_RESERVADO').values_list('detalle__clave', flat=True))
        self.assertTrue(por_clave and all(n == 1 for n in por_clave.values()), por_clave)   # una auditoría por clave
        # aislamiento: el usuario de otra empresa no creó ni cambió nada
        self.assertFalse(Auditoria.objects.filter(usuario=intruso).exists())
        self.assertFalse(InformeFinal.objects.exclude(expediente=self.exp).exists())
        proyecto = self.exp.registro.equipo.proyecto
        self.assertLessEqual(Documento.objects.filter(proyecto=proyecto, hash_sha256=hashlib.sha256(contenido).hexdigest()).count(), 1)

    def test_generacion_concurrente_un_pdf_una_auditoria_y_una_decision(self):
        informe = cierre.reservar(usuario=self.oficina, empresa=self.empresa, expediente_id=self.exp.pk, clave=uuid.uuid4())
        resultados = en_paralelo([lambda: cierre.generar(informe.pk)] * 6)
        sin_fallos(self, resultados)
        self.assertEqual(len({r[1] for r in resultados if r[0] == 'ok'}), 1)   # todos obtienen el mismo documento
        self.assertEqual(Documento.objects.filter(informe_final__isnull=False).count(), 1)
        self.assertEqual(Auditoria.objects.filter(expediente=self.exp, accion='FINAL_PDF_GENERADO').count(), 1)
        cierre.revisar(usuario=self.planta, empresa=self.empresa, informe_id=informe.pk, clave=uuid.uuid4(), decision='APROBADO', motivo='QA')
        gerente = usuario(self.empresa, 'cierre-carga', 'GERENCIA')
        k = uuid.uuid4()
        cierres = en_paralelo([lambda: cierre.cerrar(usuario=gerente, empresa=self.empresa, informe_id=informe.pk, clave=k, motivo='QA').pk] * 4)
        sin_fallos(self, cierres)
        self.assertEqual(Auditoria.objects.filter(expediente=self.exp, accion='EXPEDIENTE_CERRADO').count(), 1)


@pg
@override_settings(**FLAGS_FLUJO)
class CargaDiagnosticoTests(TransactionTestCase):
    setUp = test_taller.TallerTests.setUp
    datos = test_taller.TallerTests.datos
    crear = test_taller.TallerTests.crear
    recepcion = test_taller.TallerTests.recepcion
    preparar_solicitud = FlujoTests.preparar_solicitud

    def test_guardar_diagnosticos_simultaneos_una_edicion_por_version(self):
        self.preparar_solicitud(enviar=False)
        diag = Diagnostico.objects.get(pk=self.diag.pk)
        version = diag.version_edicion
        datos = dict(fecha=diag.fecha, fallas='Falla concurrente QA', causas='QA', componentes_afectados='QA', recomendaciones='QA',
                     conclusiones='QA', repuestos='REQUERIDOS', motivo_sin_evidencia='QA')
        mismo = uuid.uuid4()

        def guardar(clave):
            return lambda: t.guardar_revision(usuario=self.taller, empresa=self.empresa, tipo='DIAGNOSTICO', revision_id=diag.pk,
                                              version=version, clave=clave, datos=datos).pk
        resultados = en_paralelo([guardar(mismo)] * 4 + [guardar(uuid.uuid4()) for _ in range(3)])
        sin_fallos(self, resultados)
        diag.refresh_from_db()
        self.assertEqual(diag.version_edicion, version + 1)   # una sola edición aplicada sobre la versión; las demás se rechazaron o repitieron
        claves = Counter(Auditoria.objects.filter(expediente=self.exp).values_list('detalle__clave', flat=True))
        claves.pop(None, None)
        self.assertTrue(all(n == 1 for n in claves.values()), claves)   # ninguna clave auditada dos veces


@pg
@override_settings(**FLAGS_CIERRE)
class CargaCalibracionTests(TransactionTestCase):
    def setUp(self):
        self.empresa, self.oficina, self.planta, self.tecnico, self.exp, self.revisor, self.p = preparar_calibracion()
        politica = override_settings(MASISCAM_PROTOCOLOS_CALIBRACION_LOCAL=[anchor_qa(self.p)])
        politica.enable()
        self.addCleanup(politica.disable)
        validar_qa(self.empresa, self.revisor, self.p)
        self.cal = c.iniciar(usuario=self.tecnico, empresa=self.empresa, expediente_id=self.exp.pk, plantilla_id=self.p.pk, clave=uuid.uuid4())

    def test_mediciones_simultaneas_sin_duplicados_ni_errores_no_controlados(self):
        puntos = [p['codigo'] for p in self.cal.plantilla.definicion['mediciones']][:4]
        mismo = uuid.uuid4()

        def medir(punto, clave):
            return lambda: c.medir(usuario=self.tecnico, empresa=self.empresa, calibracion_id=self.cal.pk, version=1,
                                   clave=clave, punto=punto, valor='0').pk
        resultados = en_paralelo([medir(puntos[0], mismo)] * 4 + [medir(p, uuid.uuid4()) for p in puntos[1:]])
        sin_fallos(self, resultados)
        filas = Counter(MedicionCalibracion.objects.filter(calibracion=self.cal).values_list('punto', flat=True))
        self.assertTrue(all(n == 1 for n in filas.values()), filas)   # una fila por punto
        self.assertLessEqual(Auditoria.objects.filter(detalle__clave=str(mismo)).count(), 1)   # nunca dos auditorías para la misma clave
        self.assertTrue(any(r[0] == 'ok' for r in resultados))   # al menos una medición se aplicó; las demás, rechazo controlado por versión


@pg
class BloqueosNoKeyUpdateTests(TransactionTestCase):
    """FOR NO KEY UPDATE no bloquea altas que referencian la fila, pero protege su borrado; FOR UPDATE las bloqueaba."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        from django.utils import timezone
        self.empresa = Empresa.objects.create(nombre='QA BLOQUEO')
        self.user = get_user_model().objects.create_user('bloqueo-qa', password='x')
        self.proyecto = Proyecto.objects.create(empresa=self.empresa, codigo='BLQ', nombre='Bloqueo', responsable='QA',
                                                fecha_inicio=timezone.localdate(), creado_por=self.user)

    def documento(self):
        d = Documento(proyecto=self.proyecto, categoria='INFORMES', titulo='x.pdf', nombre_original='x.pdf', tipo_mime='application/pdf',
                      tamano=3, hash_sha256=uuid.uuid4().hex * 2, subido_por=self.user, publico=False)
        d.archivo.save(f'bloqueo-{uuid.uuid4().hex}.pdf', ContentFile(b'abc'), save=False)
        d.save()
        return d.pk

    def probar(self, **modo):
        tomado, liberar, resultado = Event(), Event(), {}

        def retenedor():
            connections.close_all()
            try:
                with transaction.atomic():
                    Proyecto.objects.select_for_update(of=('self',), **modo).get(pk=self.proyecto.pk)
                    tomado.set()
                    liberar.wait(30)
            finally:
                connections.close_all()

        def insertor():
            connections.close_all()
            try:
                with transaction.atomic():
                    with connection.cursor() as cur:
                        cur.execute("SET LOCAL lock_timeout='1500ms'")
                    resultado['doc'] = self.documento()
            except OperationalError as error:
                resultado['error'] = error
            finally:
                connections.close_all()
        h = Thread(target=retenedor)
        h.start()
        tomado.wait(30)
        i = Thread(target=insertor)
        i.start()
        i.join(30)
        liberar.set()
        h.join(30)
        return resultado

    def test_no_key_update_no_bloquea_altas_que_referencian_pero_for_update_si(self):
        self.assertIn('doc', self.probar(no_key=True))   # sin esperas ni ciclos
        self.assertIn('error', self.probar())   # el FOR UPDATE anterior sí bloqueaba (origen de los deadlocks)

    def test_integridad_referencial_se_mantiene(self):
        self.documento()
        self.assertEqual(Documento.objects.filter(proyecto=self.proyecto).count(), 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Documento.objects.create(proyecto_id=999999, categoria='INFORMES', titulo='x', nombre_original='x', tipo_mime='a/b', tamano=1,
                                     hash_sha256='0' * 64, subido_por=self.user, publico=False)
        self.assertTrue(Proyecto.objects.filter(pk=self.proyecto.pk).exists())
        self.assertEqual(Documento.objects.filter(proyecto=self.proyecto).count(), 1)   # no quedan documentos huérfanos ni se pierden
        with transaction.atomic():
            self.proyecto.delete()   # el borrado en cascada del esquema sigue íntegro (sin documentos huérfanos)
        self.assertFalse(Documento.objects.filter(proyecto_id=self.proyecto.pk).exists())
