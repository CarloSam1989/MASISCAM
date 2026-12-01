"""Real browser against an isolated PostgreSQL database and fictional approvals."""
import os
import re
from pathlib import Path
from unittest import skipUnless
from django.conf import settings
from django.db import connection
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client,override_settings
from django.urls import reverse
from django.utils import timezone
from . import test_flujo as qa, test_calibracion as cq, test_tecnica as tq
from . import calibracion_services as cal
from .test_operacion import presupuesto_qa
from .test_plano import foto_pieza


@skipUnless(os.environ.get('MASISCAM_BROWSER_TESTS')=='1' and connection.vendor=='postgresql','PostgreSQL aislado y navegador QA requeridos')
@override_settings(**qa.FLAGS)
class FlujoBrowserTests(StaticLiveServerTestCase):
    setUp=qa.FlujoTests.setUp
    datos=qa.FlujoTests.datos
    crear=qa.FlujoTests.crear
    recepcion=qa.FlujoTests.recepcion
    preparar_solicitud=qa.FlujoTests.preparar_solicitud

    def test_cinco_pasos_hasta_informe_y_tres_resoluciones(self):
        import uuid
        from playwright.sync_api import sync_playwright,expect
        self.preparar_solicitud(plano=True,enviar=False,confirmar=False)
        definicion=cq.definicion_qa();definicion['aplicacion'].update(marca=self.equipo.marca,modelo=self.equipo.modelo)
        protocolo=cal.crear_plantilla(usuario=self.usuarios['PLANTA'],empresa=self.empresa,clave=uuid.uuid4(),archivo=cq.protocolo_pdf(),
            datos=dict(codigo='BROWSER-QA',titulo='PROTOCOLO FICTICIO QA',tipo_equipo=self.equipo.tipo_producto,definicion=definicion,proyecto_id=self.equipo.proyecto_id))
        cal.aplicar_plantilla(usuario=self.usuarios['PLANTA'],empresa=self.empresa,plantilla_id=protocolo.pk,equipo_id=self.equipo.pk,
            clave=uuid.uuid4(),fundamento='Aplicación ficticia QA',version_equipo=definicion['aplicacion']['version_equipo'])
        policy=override_settings(MASISCAM_PROTOCOLOS_CALIBRACION_LOCAL=[cq.anchor_qa(protocolo)])
        policy.enable();self.addCleanup(policy.disable)
        revisor=tq.usuario(self.empresa,'validador-browser-flujo','PLANTA')
        cq.validar_qa(self.empresa,revisor,protocolo)
        registrado=self.crear('REGISTRO-UI-SIN-MANTENIMIENTO')
        cookies={}
        cierre_admin=tq.usuario(self.empresa,'cierre-browser-flujo','PLANTA')   # otro ADMINISTRADOR: el cierre es independiente de la revisión
        for role,user in [('TALLER',self.taller),('OFICINA',self.oficina),('PLANTA',self.usuarios['PLANTA']),('CIERRE',cierre_admin)]:
            client=Client();client.force_login(user);cookies[role]=client.cookies[settings.SESSION_COOKIE_NAME].value
        presupuesto=presupuesto_qa().read();aceptacion=tq.pdf_plano().read();foto=foto_pieza().read()
        fecha=timezone.localtime().strftime('%Y-%m-%dT%H:%M')
        output=Path(os.environ.get('MASISCAM_UI_EVIDENCE_DIR',settings.BASE_DIR/'.venv-rbac/flujo-evidencias'))
        output.mkdir(parents=True,exist_ok=True)
        flujo=self.live_server_url+reverse('masiscam:flujo_detalle',args=[self.exp.pk])
        with sync_playwright() as pw:
            browser=pw.chromium.launch(channel='msedge',headless=True)
            contexts=[]
            def pagina(role):
                context=browser.new_context(viewport={'width':1440,'height':1000})
                contexts.append(context)
                context.add_cookies([dict(name=settings.SESSION_COOKIE_NAME,value=cookies[role],url=self.live_server_url)])
                page=context.new_page()
                return page
            def capturas(page,nombre,primary=1):
                for width in (1440,768,390):
                    page.set_viewport_size({'width':width,'height':1000})
                    expect(page.locator('.mf-steps > li')).to_have_count(5)
                    expect(page.locator('main .btn-primary')).to_have_count(primary)
                    self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'))
                    page.screenshot(path=str(output/f'{nombre}-{width}.png'),full_page=True)
                page.set_viewport_size({'width':1440,'height':1000})
            def fill(form,values):
                for name,value in values.items(): form.locator(f'[name="{name}"]').fill(value)
            def primero(form,name): form.locator(f'[name="{name}"]').select_option(index=1)
            def submit(form):
                form.get_by_role('button').last.click()
                confirm=form.page.locator('.swal2-confirm:visible:enabled')
                if confirm.count():
                    expect(form.page.locator('.swal2-title')).to_have_text('Confirmar acción')
                    with form.page.expect_navigation(): confirm.click()
                expect(form.page.locator('.mf-app')).to_be_visible()
            try:
                taller=pagina('TALLER')
                taller.goto(self.live_server_url+reverse('masiscam:taller_equipo',args=[registrado.pk]))
                capturas(taller,'00-equipo-registrado')
                expect(taller.locator('input[name=instrumentos]')).to_have_count(0)
                taller.goto(flujo)
                capturas(taller,'01-seleccionar-piezas',primary=2)   # «Seleccionar piezas» (único acceso al visor) y «Validar diagnóstico»; sin «Continuar al diagnóstico» duplicado
                taller.get_by_role('link',name='Seleccionar piezas',exact=True).click()   # el enlace «Abrir plano …» ya no existe en el flujo vigente
                expect(taller.locator('#pl-app')).to_have_attribute('data-ready','true',timeout=60000)
                taller.locator('#pl-plus').click();expect(taller.locator('#pl-zoom')).to_have_text('125%')
                taller.locator('.pl-point').first.click()
                expect(taller.locator('#pl-detail')).to_contain_text('QA-PARTE')
                expect(taller.get_by_role('link',name='← Volver al trabajo',exact=True)).to_have_count(0); taller.get_by_role('link',name='Continuar al diagnóstico',exact=True).click()
                expect(taller.locator('#mf-diagnostico')).to_be_visible()   # el formulario de diagnóstico ya no está en un desplegable
                opciones=taller.locator('#mf-diagnostico [name=repuestos] option').all_inner_texts()
                self.assertIn('Se requieren repuestos',opciones);self.assertIn('No se requieren repuestos',opciones)   # selector explícito
                submit(taller.locator('#mf-diagnostico'))
                expect(taller.locator('[role=status]').first).to_contain_text('Avance registrado')   # el formulario solo guarda; el envío es un paso aparte
                for ancho in (1440,390):   # con «Enviar a OFICINA» visible: es la única acción principal y se oculta «Seleccionar piezas»
                    taller.set_viewport_size({'width':ancho,'height':1000})
                    expect(taller.get_by_role('button',name='Enviar a OFICINA',exact=True)).to_be_visible()
                    expect(taller.get_by_role('link',name='Seleccionar piezas',exact=True)).to_have_count(0)
                    expect(taller.get_by_role('button',name='Seleccionar piezas',exact=True)).to_have_count(0)
                    expect(taller.get_by_role('link',name='Historial autorizado')).to_have_count(1)
                submit(taller.locator('form').filter(has=taller.get_by_role('button',name='Enviar a OFICINA',exact=True)))
                expect(taller.locator('.mf-frozen').first).to_contain_text('Solicitud v1')
                capturas(taller,'02-solicitud-enviada',primary=0)
                planta=pagina('PLANTA')
                oficina=pagina('OFICINA');oficina.goto(self.live_server_url+reverse('masiscam:flujo_bandeja'))
                expect(oficina.get_by_role('heading',name='Solicitudes de taller',exact=True)).to_be_visible()
                oficina.get_by_role('link',name='Revisar solicitud',exact=True).click()
                cotizar=oficina.locator('form:has(input[name=fecha_cotizacion])');cotizar.get_by_role('button',name='COTIZAR',exact=True).click();fill(cotizar,{'referencia':'PRESUPUESTO BROWSER QA v1','fecha_cotizacion':fecha[:10],'k1_precio':'30.00'})
                cotizar.locator('[name=archivo]').set_input_files(dict(name='presupuesto-qa.pdf',mimeType='application/pdf',buffer=presupuesto))
                cotizar.get_by_role('button').last.click()
                expect(oficina.locator('.swal2-title')).to_have_text('Confirmar acción')
                with oficina.expect_navigation(): oficina.locator('.swal2-confirm:visible:enabled').click()
                expect(oficina).to_have_url(re.compile(r'/app/oficina/'))   # la cotización se envía a ADMINISTRADOR y OFICINA vuelve a su inicio
                # Flujo vigente: tras la cotización de OFICINA, ADMINISTRADOR aprueba el expediente (diagnóstico + cotización).
                planta.goto(flujo)
                aprobar=planta.get_by_role('button',name='Aprobar expediente',exact=True)
                expect(aprobar).to_be_visible()
                aprobar.click()
                expect(planta.locator('.swal2-title')).to_have_text('Confirmar acción')
                with planta.expect_navigation(): planta.locator('.swal2-confirm:visible:enabled').click()
                expect(planta.locator('.mf-app')).to_be_visible()
                # Flujo vigente: la aprobación de ADMINISTRADOR autoriza el mantenimiento (sin aceptación, compra, envío ni recepción de repuestos).
                oficina.goto(flujo);capturas(oficina,'03-oficina-cotizacion-enviada',primary=1)
                taller.goto(flujo)
                taller.locator('.mf-main-action').click()
                # Pantalla única de mantenimiento: componentes autorizados precargados, observaciones, fotografías y resultado.
                mant=taller.locator('form:has(input[name=resultado]),form:has(textarea[name=resultado])').first
                expect(mant.locator('input[name=componentes]')).to_have_count(1)
                expect(mant.locator('input[name=componentes]').first).to_be_checked()
                fill(mant,dict(observaciones='Montaje ficticio QA',resultado='Resultado ficticio QA'))
                mant.locator('[name=fotografias]').set_input_files(dict(name='montaje-qa.png',mimeType='image/png',buffer=foto))
                mant.get_by_role('button',name='Finalizar mantenimiento',exact=True).click()
                if taller.locator('.swal2-confirm:visible:enabled').count():
                    with taller.expect_navigation(): taller.locator('.swal2-confirm:visible:enabled').click()
                taller.wait_for_load_state()
                taller.goto(flujo);capturas(taller,'06-preparar-calibracion')
                taller.locator('.mf-main-action').click()
                taller.get_by_role('button',name='Abrir hoja de calibración',exact=True).click()
                taller.wait_for_load_state()
                hoja=taller.locator('form:has(input[name=medicion_0])')
                fill(hoja,dict(shim_posicion='Vertical superior',shim_espesor='0.50',param_3='1',param_4='1',param_8='1',param_9='1',observaciones='Hoja ficticia QA',fecha=fecha))
                for n in range(16): hoja.locator(f'[name=medicion_{n}]').fill('0')
                hoja.locator('[name=unidad_longitud]').select_option(index=1);hoja.locator('[name=unidad_presion]').select_option(index=1)
                with taller.expect_navigation(timeout=150000): hoja.get_by_role('button',name='Generar hoja de calibración',exact=True).click(no_wait_after=True)
                taller.wait_for_timeout(2500)
                taller.goto(flujo);capturas(taller,'07-informe-final')
                with taller.expect_download() as download:
                    taller.locator('.mf-main-action').click()
                self.assertTrue(download.value.suggested_filename.endswith('.pdf'))
                # Resolución 2: ADMINISTRADOR revisa el informe final; resolución 3: otro ADMINISTRADOR lo cierra (independencia de funciones).
                cierre_url=self.live_server_url+reverse('masiscam:cierre_detalle',args=[self.exp.pk])
                planta.goto(cierre_url)
                planta.locator('[name=decision]').select_option('APROBADO');planta.locator('[name=motivo]').fill('Revisión del informe final ficticia QA')
                planta.get_by_role('button',name=re.compile('Registrar'),).first.click()
                if planta.locator('.swal2-confirm:visible:enabled').count():
                    with planta.expect_navigation(): planta.locator('.swal2-confirm:visible:enabled').click()
                planta.wait_for_load_state()
                expect(planta.get_by_role('button',name='Solicitar cierre administrativo')).to_be_visible()   # la misma persona revisó: el cierre le corresponde a otra
                cierre=pagina('CIERRE');cierre.goto(cierre_url)
                cierre.locator('[name=motivo]').fill('Cierre administrativo ficticio QA')
                cierre.get_by_role('button',name='Solicitar cierre administrativo',exact=True).click()
                if cierre.locator('.swal2-confirm:visible:enabled').count():
                    with cierre.expect_navigation(): cierre.locator('.swal2-confirm:visible:enabled').click()
                cierre.wait_for_load_state()
                expect(cierre.locator('main')).to_contain_text('FINALIZADO')
                expect(cierre.get_by_role('button',name='Solicitar cierre administrativo')).to_have_count(0)
            finally:
                for context in contexts: context.close()
                browser.close()
        from .models import InformeFinal,CierreExpediente,Auditoria
        informe=InformeFinal.objects.get(expediente=self.exp)
        self.assertEqual(informe.estado,'FINALIZADO');self.assertEqual(InformeFinal.objects.filter(expediente=self.exp).count(),1)
        self.assertEqual(CierreExpediente.objects.filter(expediente=self.exp).count(),1)
        for accion in ('FINAL_REVISION','EXPEDIENTE_CERRADO'):
            self.assertEqual(Auditoria.objects.filter(expediente=self.exp,accion=accion).count(),1,accion)
