"""Deadlocks de PostgreSQL y cuota de Drive. Solo datos sintéticos; Drive siempre simulado."""
import hashlib
import threading
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import OperationalError, connection, connections, transaction
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from googleapiclient.errors import HttpError
from httplib2 import Response

from accounts.models import Empresa
from .concurrencia import ConcurrenciaMiddleware, ErrorConcurrencia, es_recuperable, reintentar_deadlock
from .models import Documento, Proyecto
from . import tasks


def deadlock_falso(codigo='40P01'):
    causa = Exception('deadlock detected'); causa.pgcode = codigo
    error = OperationalError('deadlock detected'); error.__cause__ = causa
    return error


class ReintentoDeadlockTests(TransactionTestCase):
    def test_reintenta_solo_deadlocks_y_repite_la_operacion_completa(self):
        llamadas = []
        @reintentar_deadlock
        def operacion():
            llamadas.append(1)
            if len(llamadas) < 3: raise deadlock_falso()
            return 'ok'
        self.assertEqual(operacion(), 'ok'); self.assertEqual(len(llamadas), 3)

    def test_serialization_failure_tambien_es_recuperable(self):
        self.assertTrue(es_recuperable(deadlock_falso('40001')))

    def test_errores_no_recuperables_no_se_reintentan(self):
        llamadas = []
        @reintentar_deadlock
        def operacion():
            llamadas.append(1); raise OperationalError('conexión perdida')
        with self.assertRaises(OperationalError): operacion()
        self.assertEqual(len(llamadas), 1)

    def test_agotados_los_intentos_error_claro_con_seguimiento_sin_500(self):
        @reintentar_deadlock(intentos=2, espera=0)
        def operacion(): raise deadlock_falso()
        with self.assertLogs('masiscam.concurrencia', 'ERROR') as logs, self.assertRaises(ErrorConcurrencia) as ctx:
            operacion()
        self.assertTrue(ctx.exception.seguimiento in logs.output[-1])
        self.assertIn('No se guardó ningún cambio', ctx.exception.messages[0])
        self.assertIsInstance(ctx.exception, ValidationError)   # las vistas ya lo muestran en el formulario, sin HTTP 500

    def test_dentro_de_otra_transaccion_no_se_repite_a_medias(self):
        llamadas = []
        @reintentar_deadlock
        def operacion():
            llamadas.append(1); raise deadlock_falso()
        with self.assertRaises(OperationalError), transaction.atomic():
            operacion()
        self.assertEqual(len(llamadas), 1)

    def test_deadlock_real_de_postgresql_se_resuelve_y_ambas_operaciones_terminan_una_vez(self):
        a = Empresa.objects.create(nombre='DEADLOCK A'); b = Empresa.objects.create(nombre='DEADLOCK B')
        barrera = threading.Barrier(2, timeout=20)
        resultados, intentos = [], {'x': 0, 'y': 0}
        def worker(nombre, primero, segundo):
            connections.close_all()
            try:
                @reintentar_deadlock(espera=0.05)
                def operacion():
                    intentos[nombre] += 1
                    with transaction.atomic():
                        with connection.cursor() as c:
                            c.execute('SELECT id FROM accounts_empresa WHERE id=%s FOR UPDATE', [primero])
                        if intentos[nombre] == 1:
                            try: barrera.wait()
                            except threading.BrokenBarrierError: pass
                        with connection.cursor() as c:
                            c.execute('SELECT id FROM accounts_empresa WHERE id=%s FOR UPDATE', [segundo])
                    return nombre
                resultados.append(operacion())
            finally:
                connections.close_all()
        hilos = [threading.Thread(target=worker, args=('x', a.pk, b.pk)), threading.Thread(target=worker, args=('y', b.pk, a.pk))]
        for h in hilos: h.start()
        for h in hilos: h.join(60)
        self.assertCountEqual(resultados, ['x', 'y'])   # ninguna terminó en error 500
        self.assertGreaterEqual(intentos['x'] + intentos['y'], 3)   # PostgreSQL abortó una y se repitió completa


class MiddlewareConcurrenciaTests(TestCase):
    def llamar(self, error, **extra):
        peticion = RequestFactory().post('/app/x/', **extra)
        from django.contrib.messages.storage.fallback import FallbackStorage
        peticion.session = {}; peticion._messages = FallbackStorage(peticion)
        return ConcurrenciaMiddleware(lambda r: None).process_exception(peticion, error), peticion

    def test_deadlock_sin_gestionar_redirige_con_mensaje_y_sin_traza(self):
        with self.assertLogs('masiscam.concurrencia', 'ERROR'):
            respuesta, peticion = self.llamar(deadlock_falso(), HTTP_REFERER='http://testserver/app/y/')
        self.assertEqual((respuesta.status_code, respuesta['Location']), (302, 'http://testserver/app/y/'))
        texto = ' '.join(str(m) for m in peticion._messages)
        self.assertIn('No se guardó ningún cambio', texto); self.assertNotIn('deadlock detected', texto)

    def test_referer_externo_se_ignora_y_ajax_recibe_409(self):
        with self.assertLogs('masiscam.concurrencia', 'ERROR'):
            respuesta, _ = self.llamar(deadlock_falso(), HTTP_REFERER='https://externo.example/')
        self.assertEqual(respuesta['Location'], '/app/x/')
        with self.assertLogs('masiscam.concurrencia', 'ERROR'):
            ajax, _ = self.llamar(deadlock_falso(), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(ajax.status_code, 409)

    def test_otros_errores_siguen_su_curso(self):
        self.assertIsNone(self.llamar(ValueError('x'))[0])


def cuota_403():
    cuerpo = b'{"error":{"code":403,"errors":[{"reason":"storageQuotaExceeded","message":"cuota"}]}}'
    return HttpError(Response({'status': '403'}), cuerpo)


@override_settings(GOOGLE_DRIVE_ENABLED=True, GOOGLE_DRIVE_ROOT_FOLDER_ID='raiz-qa', GOOGLE_DRIVE_CREDENTIALS_FILE='')
class DriveCuotaTests(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(nombre='QA DRIVE')
        from django.contrib.auth import get_user_model
        usuario = get_user_model().objects.create_user('drive-qa', password='x')
        from django.utils import timezone
        proyecto = Proyecto.objects.create(empresa=self.empresa, codigo='DRV', nombre='Drive QA', responsable='QA',
                                           fecha_inicio=timezone.localdate(), creado_por=usuario, drive_folder_id='carpeta-qa')
        contenido = b'%PDF-1.7 sintetico'
        self.doc = Documento(proyecto=proyecto, categoria='INFORMES', titulo='informe.pdf', nombre_original='informe.pdf',
                             tipo_mime='application/pdf', tamano=len(contenido), hash_sha256=hashlib.sha256(contenido).hexdigest(),
                             subido_por=usuario, publico=False)
        self.doc.archivo.save('informe-qa.pdf', ContentFile(contenido), save=False); self.doc.save()
        self.hash, self.ruta = self.doc.hash_sha256, self.doc.archivo.name

    def servicio(self, error):
        servicio = MagicMock(); servicio.subir_documento.side_effect = error
        return patch('masiscam.services.GoogleDriveService', return_value=servicio), servicio

    def test_403_cuota_deja_pendiente_conserva_local_y_no_reintenta(self):
        parche, servicio = self.servicio(cuota_403())
        with parche, self.assertLogs('masiscam.tasks', 'WARNING') as logs:
            resultado = tasks.sincronizar_documento.apply(args=[self.doc.pk])
        self.assertEqual(resultado.status, 'SUCCESS')   # no se lanza DriveSyncError: Celery no programa reintentos
        self.assertEqual(servicio.subir_documento.call_count, 1)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.estado_sincronizacion, 'PENDIENTE')
        self.assertEqual(self.doc.error_sincronizacion, tasks.MENSAJE_CUOTA_DRIVE)
        self.assertEqual((self.doc.hash_sha256, self.doc.archivo.name), (self.hash, self.ruta))   # PDF local y SHA-256 intactos
        self.assertTrue(self.doc.archivo.storage.exists(self.ruta))
        self.assertIn('DRIVE_CUOTA_EXCEDIDA', ' '.join(logs.output))
        self.assertNotIn('storageQuotaExceeded', ' '.join(logs.output))   # sin cuerpos del proveedor en los logs

    def test_otro_403_o_error_de_conexion_conserva_el_reintento_normal(self):
        for error in (HttpError(Response({'status': '403'}), b'{"error":{"errors":[{"reason":"forbidden"}]}}'), ConnectionError('caída')):
            parche, servicio = self.servicio(error)
            with parche, self.assertLogs('masiscam.tasks', 'WARNING'), self.assertRaises(tasks.DriveSyncError):
                tasks.sincronizar_documento.run(self.doc.pk)
            self.doc.refresh_from_db(); self.assertEqual(self.doc.estado_sincronizacion, 'ERROR')

    def test_reintento_controlado_cuando_se_libera_la_cuota(self):
        parche, _ = self.servicio(cuota_403())
        with parche, self.assertLogs('masiscam.tasks', 'WARNING'):
            tasks.sincronizar_documento.apply(args=[self.doc.pk])
        from django.core.management import call_command
        from io import StringIO
        salida = StringIO()
        call_command('reintentar_drive_documentos', '--simular', stdout=salida)
        self.assertIn('1 documento', salida.getvalue())
        with patch('masiscam.management.commands.reintentar_drive_documentos.encolar_drive', return_value=True) as encolar:
            call_command('reintentar_drive_documentos', stdout=StringIO())
        encolar.assert_called_once_with(tasks.sincronizar_documento, self.doc.pk)
        servicio = MagicMock(); servicio.subir_documento.return_value = {'id': 'remoto-qa', 'webViewLink': 'v', 'webContentLink': 'd'}
        with patch('masiscam.services.GoogleDriveService', return_value=servicio):
            tasks.sincronizar_documento.run(self.doc.pk)
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.estado_sincronizacion, self.doc.drive_file_id, self.doc.error_sincronizacion), ('SINCRONIZADO', 'remoto-qa', ''))

    def test_documento_archivado_no_se_toca(self):
        Documento.objects.filter(pk=self.doc.pk).update(estado_sincronizacion='ARCHIVADO')
        parche, servicio = self.servicio(cuota_403())
        with parche: tasks.sincronizar_documento.run(self.doc.pk)
        servicio.subir_documento.assert_not_called()


from . import cierre_services as cierre
from .models import Auditoria, InformeFinal
from .test_cierre import FLAGS as FLAGS_CIERRE, preparar_final
from .test_calibracion import anchor_qa


@override_settings(**FLAGS_CIERRE)
class ReintentoIdempotenteTests(TransactionTestCase):
    """Deadlock simulado a mitad de la operación: se repite completa y no deja informes, PDFs ni auditorías duplicados."""

    def setUp(self):
        self.empresa, self.oficina, self.planta, self.tecnico, self.exp, self.p = preparar_final()
        politica = override_settings(MASISCAM_PROTOCOLOS_CALIBRACION_LOCAL=[anchor_qa(self.p)])
        politica.enable(); self.addCleanup(politica.disable)

    def test_reserva_con_deadlock_en_el_primer_intento_no_duplica(self):
        import uuid
        original = cierre.snapshot; llamadas = []
        def con_deadlock(*args, **kwargs):
            llamadas.append(1)
            if len(llamadas) == 1: raise deadlock_falso()
            return original(*args, **kwargs)
        clave = uuid.uuid4()
        with patch.object(cierre, 'snapshot', side_effect=con_deadlock), self.assertLogs('masiscam.concurrencia', 'WARNING'):
            informe = cierre.reservar(usuario=self.oficina, empresa=self.empresa, expediente_id=self.exp.pk, clave=clave)
        self.assertGreaterEqual(len(llamadas), 2)   # el primer intento se revirtió por completo y se repitió
        # doble clic posterior con la misma clave: devuelve el mismo informe, sin nuevas filas ni auditorías
        otra = cierre.reservar(usuario=self.oficina, empresa=self.empresa, expediente_id=self.exp.pk, clave=clave)
        self.assertEqual(informe.pk, otra.pk)
        self.assertEqual(InformeFinal.objects.filter(expediente=self.exp).count(), 1)
        self.assertEqual(Auditoria.objects.filter(expediente=self.exp, accion='FINAL_RESERVADO').count(), 1)

    def test_pdf_final_con_deadlock_al_guardar_se_repite_y_queda_un_solo_documento(self):
        import uuid
        informe = cierre.reservar(usuario=self.oficina, empresa=self.empresa, expediente_id=self.exp.pk, clave=uuid.uuid4())
        original = cierre.vigente; llamadas = []
        def con_deadlock(*args, **kwargs):
            llamadas.append(1)
            if len(llamadas) == 1: raise deadlock_falso()
            return original(*args, **kwargs)
        with patch.object(cierre, 'vigente', side_effect=con_deadlock), self.assertLogs('masiscam.concurrencia', 'WARNING'):
            documento = cierre.generar(informe.pk)
        self.assertEqual(cierre.generar(informe.pk), documento)
        self.assertEqual(Documento.objects.filter(informe_final__isnull=False).count(), 1)
        self.assertEqual(Auditoria.objects.filter(expediente=self.exp, accion='FINAL_PDF_GENERADO').count(), 1)


class MiddlewareNoEnmascaraTests(TestCase):
    """El middleware solo atiende deadlocks recuperables: integridad y demás fallos siguen siendo errores, nunca éxitos aparentes."""

    def llamar(self, error):
        from django.contrib.messages.storage.fallback import FallbackStorage
        peticion = RequestFactory().post('/app/x/')
        peticion.session = {}
        peticion._messages = FallbackStorage(peticion)
        return ConcurrenciaMiddleware(lambda r: None).process_exception(peticion, error), peticion

    def test_integridad_y_otros_fallos_no_se_convierten_en_exito(self):
        from django.db import IntegrityError, DatabaseError
        for error in (IntegrityError('unique violation'), DatabaseError('x'), OperationalError('conexión perdida'),
                      OperationalError('sin pgcode'), RuntimeError('x')):
            respuesta, peticion = self.llamar(error)
            self.assertIsNone(respuesta, type(error))   # Django sigue su curso: 500 registrado, no redirección con aspecto de éxito
            self.assertEqual(list(peticion._messages), [])

    def test_el_mensaje_de_concurrencia_es_de_error_nunca_de_exito(self):
        from django.contrib.messages import constants
        with self.assertLogs('masiscam.concurrencia', 'ERROR'):
            respuesta, peticion = self.llamar(deadlock_falso())
        self.assertEqual([m.level for m in peticion._messages], [constants.ERROR])
        self.assertNotIn('guardó correctamente', ' '.join(str(m) for m in peticion._messages).lower())
