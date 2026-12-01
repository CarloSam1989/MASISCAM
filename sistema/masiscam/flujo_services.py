"""Orquestación del relevo operativo, sin sustituir las reglas de las fases 2–6."""
from datetime import date
import uuid
from urllib.parse import quote
from decimal import Decimal, InvalidOperation, localcontext
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Sum, Max
from django.utils import timezone
from . import tecnica_services as t, operacion_services as o
from .models import (SolicitudRepuestos, AdquisicionRepuesto, EnvioRepuestos, DetalleEnvio,
    ConfirmacionEnvio, RecepcionLineaEnvio, Diagnostico, PiezaRequerida, Documento)
from .recepcion_services import _hash, verificar_copia_persistente, evento
from .concurrencia import reintentar_deadlock

LECTORES = {'TALLER', 'OFICINA', 'ADMIN'}


def fuentes_revision_conjunta(propuesta):
    diag=propuesta.diagnostico
    return dict(diagnostico=diag.pk,revision=diag.revision,edicion=diag.version_edicion,
        datos={name:str(getattr(diag,name) or '') for name in t.DIA_FIELDS},
        inspeccion=diag.inspeccion_id,edicion_inspeccion=diag.inspeccion.version_edicion,
        datos_inspeccion={name:str(getattr(diag.inspeccion,name) or '') for name in t.INS_FIELDS},
        piezas=_filas(diag),evidencias=[dict(documento=e.documento_id,hash=e.documento.hash_sha256)
            for e in t._evidencias(diag)],propuesta=propuesta.pk,version=propuesta.version,
        cotizacion=propuesta.snapshot,alcance=propuesta.alcance,observaciones=propuesta.observaciones,
        pdfs=[dict(documento=e.documento_id,hash=e.documento.hash_sha256)
            for e in propuesta.evidencias.select_related('documento').order_by('pk')])


def aprobacion_conjunta_vigente(propuesta):
    from .models import RevisionAdministrativa
    if o.PropuestaComercial.objects.filter(expediente=propuesta.expediente,version__gt=propuesta.version).exists():return False
    revision=RevisionAdministrativa.objects.filter(expediente=propuesta.expediente).order_by('-pk').first()
    # Historic authorizations keep their original rules until explicitly reviewed.
    if not revision and not propuesta.snapshot.get('revision_conjunta_requerida'): return True
    return bool(revision and revision.decision=='APROBADO' and revision.propuesta_id==propuesta.pk
        and revision.diagnostico_id==propuesta.diagnostico_id and t.vigente(propuesta.diagnostico)
        and revision.huella==t._digest(revision.snapshot)
        and revision.snapshot==fuentes_revision_conjunta(propuesta))


@reintentar_deadlock
@transaction.atomic
def revisar_expediente(*,usuario,empresa,expediente_id,diagnostico_id,propuesta_id,decision,motivo='',destino='AMBOS',clave):
    from .models import RevisionAdministrativa,Diagnostico
    exp=expediente(usuario,empresa,expediente_id,{'ADMIN'},True)
    payload=dict(diagnostico=diagnostico_id,propuesta=propuesta_id,decision=decision,motivo=motivo.strip(),destino=destino)
    old=t._retry(exp,clave,'EXPEDIENTE_REVISADO',payload)
    if old:return RevisionAdministrativa.objects.get(pk=old)
    prop=o.PropuestaComercial.objects.filter(expediente=exp).order_by('-version').first()
    diag=Diagnostico.objects.filter(expediente=exp).order_by('-revision').first()
    if not prop or not diag or prop.pk!=propuesta_id or diag.pk!=diagnostico_id or prop.diagnostico_id!=diag.pk:
        raise ValidationError('Falta diagnóstico o cotización vigente, o las versiones fueron sustituidas. Recargue el expediente.')
    if not t.vigente(diag) or (decision=='APROBADO' and not diag.enviado_en):
        raise ValidationError('TALLER debe completar y enviar el diagnóstico para revisión.')
    if usuario.pk in t._autores(diag) or usuario.pk==prop.autor_id:
        raise PermissionDenied('No puede aprobar ni devolver su propio trabajo o sus fuentes.')
    if decision not in {'APROBADO','DEVUELTO'} or destino not in {'TALLER','OFICINA','AMBOS'}:
        raise ValidationError('Decisión o destinatario inválido.')
    if len(motivo)>2000 or (decision=='DEVUELTO' and not motivo.strip()):
        raise ValidationError('La devolución exige un motivo de hasta 2000 caracteres.')
    pdfs=list(prop.evidencias.select_related('documento').filter(documento__tipo_mime='application/pdf'))
    if decision=='APROBADO':
        if not pdfs:raise ValidationError('Falta el PDF de la cotización de OFICINA.')
        if not prop.snapshot.get('presupuesto_referencia'):raise ValidationError('Falta el número de cotización.')
        for ev in pdfs:t.documento_valido(ev.documento,empresa)
        if not t._aprobado(diag):
            t.decidir_diagnostico(usuario=usuario,empresa=empresa,diagnostico_id=diag.pk,decision='APROBADO',
                motivo='Revisión conjunta de diagnóstico y cotización.',clave=uuid.uuid5(uuid.UUID(str(clave)),'tecnica'))
        informe=t.reservar_informe(usuario=usuario,empresa=empresa,diagnostico_id=diag.pk,
            clave=uuid.uuid5(uuid.UUID(str(clave)),'informe'))
        t.generar_informe(informe.pk)
        informe.refresh_from_db()
    else:informe=None
    prop=o.PropuestaComercial.objects.get(pk=prop.pk)
    snap=fuentes_revision_conjunta(prop)
    if decision=='APROBADO' and aprobacion_conjunta_vigente(prop):
        anterior=RevisionAdministrativa.objects.filter(expediente=exp).order_by('-pk').first()
        if anterior:
            t._event(exp,usuario,clave,'EXPEDIENTE_REVISADO',payload,anterior.pk)
            return anterior
    result=t._save(RevisionAdministrativa(expediente=exp,autor=usuario,clave=clave,diagnostico=diag,propuesta=prop,
        informe=informe,decision=decision,destino=destino,motivo=motivo.strip(),snapshot=snap,huella=t._digest(snap)))
    t._event(exp,usuario,clave,'EXPEDIENTE_REVISADO',payload,result.pk)
    if decision=='DEVUELTO' and destino in {'TALLER','AMBOS'} and diag.enviado_en:
        t.crear_revision(usuario=usuario,empresa=empresa,expediente_id=exp.pk,tipo='DIAGNOSTICO',
            motivo=motivo.strip(),clave=uuid.uuid5(uuid.UUID(str(clave)),'correccion'))
    return result


def expediente(usuario, empresa, pk, roles=None, lock=False):
    # Reception/inspection/parts belong to phase 3, not commercial operation.
    return t.expediente_autorizado(usuario, empresa, pk, roles or LECTORES, lock)


def solicitud(usuario, empresa, pk, roles=None, lock=False, *, para_cotizacion=False):
    if para_cotizacion:
        t.autorizar_tecnica(usuario, empresa, {'OFICINA'})
    else:
        o.autorizar(usuario, empresa, roles or LECTORES)
    obj = SolicitudRepuestos.objects.filter(pk=pk).first()
    if not obj:
        raise PermissionDenied('Solicitud no disponible.')
    exp = expediente(usuario, empresa, obj.expediente_id, roles, lock)
    if t._digest(obj.snapshot) != obj.huella:
        raise ValidationError('La solicitud no conserva su huella original.')
    return obj, exp


def _conceptos(diag):
    return [dict(id=c.pk, tipo=c.tipo, descripcion=c.descripcion, cantidad=format(c.cantidad.normalize(), 'f'), unidad=c.unidad)
            for c in diag.conceptos.order_by('pk')]


def _filas(diag):
    filas = []
    for pieza in diag.piezas.order_by('pk'):
        fotos = []
        for ev in pieza.fotografias.select_related('documento').order_by('pk'):
            t.documento_valido(ev.documento, diag.expediente.empresa)
            fotos.append(dict(documento=ev.documento_id, hash=ev.documento.hash_sha256, leyenda=ev.leyenda))
        filas.append(dict(pieza=pieza.pk, codigo=pieza.numero_parte, descripcion=pieza.descripcion,
            cantidad=str(pieza.cantidad), unidad=pieza.unidad, condicion=pieza.condicion,
            accion=pieza.accion, observaciones=pieza.observaciones, origen=pieza.snapshot, fotos=fotos))
    return filas


@transaction.atomic
def enviar_solicitud(*, usuario, empresa, diagnostico_id, version, clave, datos=None, preliminar=False):
    diag = Diagnostico.objects.get(pk=diagnostico_id)
    exp = expediente(usuario, empresa, diag.expediente_id, {'TALLER'}, True)
    diag.refresh_from_db()
    try: version=int(version)
    except (ValueError,TypeError): raise ValidationError('Versión de borrador inválida.') from None
    payload = dict(diagnostico=diag.pk, version=version, datos=datos)
    if preliminar:
        payload['preliminar'] = True
    old = t._retry(exp, clave, 'SOLICITUD_OFICINA_ENVIADA', payload)
    if old:
        return SolicitudRepuestos.objects.get(pk=old)
    if diag.tecnico_id != usuario.pk or not t.vigente(diag):
        raise PermissionDenied('Solo el responsable asignado envía su diagnóstico vigente.')
    previa = SolicitudRepuestos.objects.filter(diagnostico=diag).first()
    if previa:
        if datos is not None and (set(datos)-set(t.DIA_FIELDS) or any(str(value or '')!=str(getattr(diag,field,None) or '') for field,value in datos.items())):
            raise ValidationError('La solicitud está congelada. ADMINISTRADOR debe autorizar una revisión para modificarla.')
        t._event(exp,usuario,clave,'SOLICITUD_OFICINA_ENVIADA',payload,previa.pk)
        return previa
    if not diag.piezas.exists() and diag.repuestos!='SIN_REPUESTOS' and (datos or {}).get('repuestos')!='SIN_REPUESTOS':
        raise ValidationError('Seleccione piezas o declare expresamente que no se requieren repuestos.')
    if preliminar and not diag.enviado_en:
        t._editable(usuario, empresa, diag, version)
    if not diag.enviado_en and not preliminar:
        if datos is not None:
            diag=t.guardar_revision(usuario=usuario,empresa=empresa,tipo='DIAGNOSTICO',revision_id=diag.pk,
                version=version,clave=uuid.uuid5(uuid.UUID(str(clave)),'guardar'),datos=datos)
        diag = t.enviar_revision(usuario=usuario, empresa=empresa, tipo='DIAGNOSTICO', revision_id=diag.pk,
            version=diag.version_edicion, clave=uuid.uuid5(uuid.UUID(str(clave)), 'diagnostico'))
    snap = dict(expediente=exp.numero, cliente=exp.recepcion.snapshot,
        diagnostico=diag.pk, revision=diag.revision, responsable=usuario.username, piezas=_filas(diag),
        conceptos=_conceptos(diag))
    if preliminar:
        snap['preliminar'] = True
    obj = t._save(SolicitudRepuestos(expediente=exp, autor=usuario, clave=clave, diagnostico=diag,
        version=(exp.solicitudrepuestos_set.aggregate(n=Max('version'))['n'] or 0)+1,
        snapshot=snap, huella=t._digest(snap)))
    t._event(exp,usuario,clave,'SOLICITUD_OFICINA_ENVIADA',payload,obj.pk)
    return obj


def vigente(obj):
    if not t.vigente(obj.diagnostico) or _filas(obj.diagnostico) != obj.snapshot['piezas']:
        raise ValidationError('Solicitud sustituida o fuentes distintas; se requiere una nueva revisión.')
    if 'conceptos' in obj.snapshot and _conceptos(obj.diagnostico) != obj.snapshot['conceptos']:
        raise ValidationError('Los trabajos y consumibles del diagnóstico cambiaron; se requiere una nueva revisión.')


def autorizacion(obj):
    vigente(obj)
    auth = o.exigir_autorizacion(obj.expediente)
    if auth.propuesta.diagnostico_id != obj.diagnostico_id:
        raise ValidationError('La autorización no corresponde a la solicitud vigente.')
    if auth.propuesta.snapshot.get('propuesta_origen'):
        raise ValidationError('Aceptación parcial: revise la solicitud y cotización con las piezas y cantidades aceptadas. No se compra ni envía automáticamente el listado original completo.')
    return auth


def valorar_cotizacion(diag, detalle):
    """Servicios y consumibles aportados por OFICINA; cantidades y totales se recalculan en el servidor.
    Los repuestos de TALLER son informativos: nunca forman parte de las líneas ni del total."""
    from datetime import date
    if not isinstance(detalle,dict) or detalle.get('moneda','USD')!='USD':
        raise ValidationError('Las nuevas cotizaciones se registran exclusivamente en USD.')
    filas=detalle.get('lineas')
    if not isinstance(filas,list) or not filas or len(filas)>200:
        raise ValidationError('Indique al menos un servicio o consumible cotizado.')
    sol=SolicitudRepuestos.objects.filter(diagnostico=diag).first()
    if not sol:
        raise ValidationError('Solo se cotiza sobre un diagnóstico validado y enviado por TALLER.')
    conceptos={c['id']:c for c in sol.snapshot.get('conceptos',[])}
    componentes={p['pieza']:p for p in sol.snapshot.get('piezas',[])}
    result=[]; total=Decimal('0'); vistos=set(); asociados=set()
    def precio_de(fila):
        try: precio=Decimal(str(fila.get('precio_unitario')))
        except (InvalidOperation,ValueError): raise ValidationError('Precio inválido.') from None
        if not precio.is_finite() or precio<0 or precio>=Decimal('1000000000000') or precio.as_tuple().exponent < -2:
            raise ValidationError('Precio no negativo, con un máximo de dos decimales y doce enteros.')
        return precio
    for fila in filas:
        if not isinstance(fila,dict) or 'pieza' in fila: raise ValidationError('Línea de cotización inválida: los repuestos no se cotizan.')
        precio=precio_de(fila)
        if fila.get('concepto') is not None:
            cid=fila['concepto']
            if type(cid) is not int or cid not in conceptos or cid in vistos:
                raise ValidationError('Concepto ajeno, inexistente o duplicado: la cotización parte del diagnóstico enviado.')
            vistos.add(cid); c=conceptos[cid]
            tipo,descripcion,unidad,cantidad,extra=c['tipo'],c['descripcion'],c['unidad'],Decimal(c['cantidad']),dict(concepto=cid,origen='TALLER')
        else:
            tipo=str(fila.get('tipo','SERVICIO')).strip().upper(); descripcion=str(fila.get('descripcion','')).strip()
            unidad=str(fila.get('unidad','')).strip(); justificacion=str(fila.get('justificacion','')).strip()
            if tipo not in {'SERVICIO','CONSUMIBLE'} or not descripcion or len(descripcion)>500 or not unidad or len(unidad)>40:
                raise ValidationError('Cada línea adicional requiere tipo, descripción y unidad.')
            if not justificacion or len(justificacion)>1000:
                raise ValidationError('Todo servicio no registrado por TALLER exige justificación; será revisado antes de la aprobación.')
            try: cantidad=Decimal(str(fila.get('cantidad')))
            except (InvalidOperation,ValueError): raise ValidationError('Cantidad inválida.') from None
            if not cantidad.is_finite() or cantidad<=0 or cantidad>=Decimal('100000000000000') or cantidad.as_tuple().exponent < -6:
                raise ValidationError('Cantidad positiva con un máximo de seis decimales.')
            extra=dict(concepto=None,origen='OFICINA',justificacion=justificacion,requiere_revision_tecnica=True)
            if fila.get('componente') is not None:   # COTIZAR: trabajo técnico asociado a un componente de TALLER (no vende el repuesto)
                pid=fila['componente']
                if type(pid) is not int or pid not in componentes or pid in asociados:
                    raise ValidationError('Componente ajeno, inexistente o con trabajo duplicado: reutilice el trabajo ya asociado.')
                asociados.add(pid); comp=componentes[pid]
                extra.update(componente=pid,componente_codigo=comp.get('codigo',''),componente_descripcion=comp.get('descripcion',''),
                    componente_posicion=(comp.get('origen') or {}).get('posicion',''))
        with localcontext() as context:
            context.prec=50
            subtotal=(cantidad*precio).quantize(Decimal('.01')); total+=subtotal
        result.append(dict(tipo=tipo,descripcion=descripcion,cantidad=format(cantidad.normalize(),'f'),unidad=unidad,
            precio_unitario=format(precio,'.2f'),total=format(subtotal,'.2f'),**extra))
    if vistos!=set(conceptos): raise ValidationError('Asigne precio a todos los trabajos y consumibles registrados por TALLER.')
    factura=detalle.get('factura') or {}
    if not isinstance(factura,dict): raise ValidationError('Referencia de factura inválida.')
    numero=str(factura.get('numero','')).strip(); fecha=str(factura.get('fecha','')).strip()
    if len(numero)>200: raise ValidationError('Número de factura demasiado extenso.')
    if fecha:
        try: date.fromisoformat(fecha)
        except ValueError: raise ValidationError('Fecha de factura inválida.') from None
    # El formulario exige la fecha; una llamada interna sin ella conserva la fecha de hoy (nunca queda vacía).
    fecha_cot=str(detalle.get('fecha') or timezone.localdate().isoformat()).strip()
    try: date.fromisoformat(fecha_cot)
    except ValueError: raise ValidationError('La fecha de la cotización es obligatoria y debe ser válida.') from None
    condiciones=str(detalle.get('condiciones','')).strip()
    if len(condiciones)>20000: raise ValidationError('Condiciones comerciales demasiado extensas.')
    return dict(moneda='USD',fecha=fecha_cot,lineas=result,condiciones=condiciones,
        total=format(total,'.2f'),factura=dict(numero=numero,fecha=fecha))


def _fecha_es(iso):
    try: return date.fromisoformat(str(iso)).strftime('%d/%m/%Y') if iso else ''
    except ValueError: return ''


@transaction.atomic
def generar_cotizacion_pdf(*,usuario,empresa,propuesta_id):
    """Una copia inmutable por versión, protegida por el bloqueo del expediente."""
    propuesta=o.PropuestaComercial.objects.get(pk=propuesta_id)
    exp=expediente(usuario,empresa,propuesta.expediente_id,{'OFICINA'},True)
    clave=uuid.uuid5(propuesta.clave,'cotizacion-pdf-v1')
    existente=propuesta.evidencias.filter(clave=clave).select_related('documento').first()
    if existente:
        t.documento_valido(existente.documento,empresa)
        return existente
    precios=propuesta.snapshot.get('cotizacion')
    if propuesta.snapshot.get('propuesta_origen'):
        raise ValidationError('Prepare una nueva cotización valorada con el alcance parcial acordado.')
    if not precios or precios.get('moneda')!='USD':
        raise ValidationError('Guarde una cotización valorada en USD antes de generar su PDF.')
    sol=SolicitudRepuestos.objects.get(diagnostico=propuesta.diagnostico)
    if t._digest(sol.snapshot)!=sol.huella: raise ValidationError('Solicitud sin integridad documental.')
    lineas=[]
    for fila in precios['lineas']:
        if 'pieza' in fila:   # cotizaciones históricas valoradas por pieza: se conservan tal como se registraron
            fuente=next((r for r in sol.snapshot['piezas'] if r['pieza']==fila['pieza']),{})
            fila=dict(tipo='REPUESTO (histórico)',descripcion=fuente.get('descripcion',''),cantidad=fila['cantidad'],
                unidad=fuente.get('unidad',''),precio_unitario=fila['precio_unitario'],total=fila['total'])
        lineas.append(fila)
    repuestos=[]
    for fuente in sol.snapshot['piezas']:
        origen=fuente.get('origen') or {}
        compat=(f"Plano {origen['referencia']} r{origen.get('revision','')}"+(' (provisional)' if origen.get('provisional') else '')) if origen.get('referencia') else 'Sin plano de referencia'
        repuestos.append(dict(posicion=origen.get('posicion',''),codigo=fuente['codigo'],descripcion=fuente['descripcion'],
            cantidad=format(Decimal(fuente['cantidad']).normalize(),'f'),unidad=fuente['unidad'],compatibilidad=compat))
    diag=propuesta.diagnostico
    diagnostico=dict(fallas=diag.fallas,causas=diag.causas,componentes_afectados=diag.componentes_afectados,
        recomendaciones=diag.recomendaciones,conclusiones=diag.conclusiones,revision=diag.revision)
    from .flujo_pdf import cotizacion_comercial
    contenido=cotizacion_comercial(dict(referencia=propuesta.snapshot['presupuesto_referencia'],
        version=propuesta.version,fecha=_fecha_es(precios.get('fecha')) or timezone.localtime(propuesta.creado_en).strftime('%d/%m/%Y'),
        factura=precios.get('factura') or {},
        cliente=propuesta.snapshot['cliente'],expediente=propuesta.snapshot['numero'],lineas=lineas,repuestos=repuestos,diagnostico=diagnostico,
        total=precios['total'],observaciones=propuesta.observaciones,condiciones=precios.get('condiciones','')))
    archivo=ContentFile(contenido,name=f'cotizacion-v{propuesta.version}.pdf')
    archivo.content_type='application/pdf'
    evidencia=o._evidencia(propuesta,usuario,archivo,
        'DOCUMENTO',f'Cotización MASISCAM v{propuesta.version}',clave)
    t._event(exp,usuario,clave,'COTIZACION_PDF_GENERADO',dict(propuesta=propuesta.pk,version=propuesta.version,
        hash=evidencia.documento.hash_sha256,solicitud_sha=sol.huella),evidencia.pk)
    return evidencia


@transaction.atomic
def cotizar(*, usuario, empresa, solicitud_id, clave, referencia, observaciones='', archivo=None, cotizacion=None):
    obj, exp = solicitud(usuario,empresa,solicitud_id,{'OFICINA'},True,para_cotizacion=True)
    vigente(obj)
    payload=None
    if cotizacion is not None:
        cotizacion=valorar_cotizacion(obj.diagnostico,cotizacion)
        payload=dict(solicitud=obj.pk,referencia=referencia,observaciones=observaciones,cotizacion=cotizacion,
            hash=_hash(archivo) if archivo else None)
        old=t._retry(exp,clave,'OFICINA_COTIZACION',payload)
        if old: return o.PropuestaComercial.objects.get(pk=old)
    # Reuse an existing proposal for this diagnosis; no retyping or parallel budget.
    anterior = o.PropuestaComercial.objects.filter(expediente=exp).order_by('-version').first()
    if anterior and anterior.diagnostico_id == obj.diagnostico_id and cotizacion is None:
        return anterior
    if (anterior and anterior.diagnostico_id==obj.diagnostico_id and cotizacion==anterior.snapshot.get('cotizacion')
            and referencia.strip()==anterior.snapshot.get('presupuesto_referencia') and observaciones==anterior.observaciones
            and (not archivo or anterior.evidencias.filter(documento__hash_sha256=_hash(archivo)).exists())
            and (not hasattr(anterior,'decision') or anterior.decision.decision=='APROBADO')):
        t._event(exp,usuario,clave,'OFICINA_COTIZACION',payload,anterior.pk)
        return anterior
    if not t.vigente(obj.diagnostico):
        raise ValidationError('El diagnóstico fue sustituido; utilice la solicitud vigente.')
    if t._aprobado(obj.diagnostico):
        informe = t.reservar_informe(usuario=usuario,empresa=empresa,diagnostico_id=obj.diagnostico_id,
            clave=uuid.uuid5(uuid.UUID(str(clave)), 'informe'))
        t.generar_informe(informe.pk)
    alcance = '\n'.join(f"{p['cantidad']} · {p['codigo'] or 'Código pendiente'} · {p['descripcion']} · {p['accion']}" for p in obj.snapshot['piezas'])
    if not obj.snapshot['piezas']:
        alcance='Trabajo declarado sin repuestos.\n'+obj.diagnostico.recomendaciones+'\n'+obj.diagnostico.conclusiones
    datos=dict(alcance=alcance,observaciones=observaciones,presupuesto_referencia=referencia)
    if cotizacion is not None:
        datos['cotizacion']=cotizacion
        servicios='\n'.join(f"{r['tipo'].capitalize()}: {r['cantidad']} {r['descripcion']} · unitario {r['precio_unitario']} · total {r['total']}" for r in cotizacion['lineas'])
        datos['alcance']=('Servicios cotizados ('+cotizacion['moneda']+'):\n'+servicios+'\nTotal: '+cotizacion['total']
            +'\nRepuestos requeridos (informativos, no incluidos en el valor):\n'+alcance
            +'\nCondiciones comerciales: '+cotizacion['condiciones'])
    result=o.proponer(usuario=usuario,empresa=empresa,expediente_id=exp.pk,diagnostico_id=obj.diagnostico_id,
        clave=uuid.uuid5(uuid.UUID(str(clave)),'propuesta') if payload else clave, datos=datos,archivo=archivo)
    if payload:
        generar_cotizacion_pdf(usuario=usuario,empresa=empresa,propuesta_id=result.pk)
        t._event(exp,usuario,clave,'OFICINA_COTIZACION',payload,result.pk)
    return result


@transaction.atomic
def adquirir(*, usuario, empresa, solicitud_id, pieza_id, cantidad, proveedor, referencia, fecha, clave,
             archivo=None, observaciones=''):
    obj, exp = solicitud(usuario,empresa,solicitud_id,{'OFICINA'},True)
    auth = autorizacion(obj)
    n = o._cantidad(cantidad); o._fecha(fecha)
    payload = dict(solicitud=obj.pk,pieza=pieza_id,cantidad=str(n),proveedor=proveedor,referencia=referencia,
        fecha=fecha.isoformat(),observaciones=observaciones,hash=_hash(archivo) if archivo else None)
    old = t._retry(exp,clave,'REPUESTO_ADQUIRIDO',payload)
    if old: return AdquisicionRepuesto.objects.get(pk=old)
    pieza = PiezaRequerida.objects.filter(pk=pieza_id,diagnostico=obj.diagnostico).first()
    if not pieza or not pieza.unidad or not proveedor.strip() or not referencia.strip():
        raise ValidationError('Pieza de la solicitud, unidad, proveedor/procedencia y referencia documental obligatorios.')
    comprado = obj.adquisiciones.filter(pieza=pieza).aggregate(n=Sum('cantidad'))['n'] or Decimal('0')
    if comprado+n > pieza.cantidad:
        raise ValidationError('La adquisición supera la cantidad solicitada. Se requiere una revisión y autorización del nuevo alcance.')
    doc = t.guardar_archivo(usuario=usuario,empresa=empresa,proyecto=exp.registro.equipo.proyecto,
        equipo=exp.registro.equipo,archivo=archivo,categoria='OTROS') if archivo else None
    result = t._save(AdquisicionRepuesto(expediente=exp,autor=usuario,clave=clave,solicitud=obj,pieza=pieza,
        autorizacion=auth,fecha=fecha,proveedor=proveedor.strip(),referencia=referencia.strip(),cantidad=n,
        unidad=pieza.unidad,documento=doc,observaciones=observaciones.strip()))
    t._event(exp,usuario,clave,'REPUESTO_ADQUIRIDO',payload,result.pk)
    return result


def disponible(adquisicion):
    return adquisicion.cantidad - (adquisicion.envios.aggregate(n=Sum('cantidad'))['n'] or Decimal('0'))


@transaction.atomic
def enviar_repuestos(*,usuario,empresa,solicitud_id,numero_guia,fecha,lineas,clave):
    obj, exp = solicitud(usuario,empresa,solicitud_id,{'OFICINA'},True)
    auth = autorizacion(obj); o._fecha(fecha)
    payload = dict(solicitud=obj.pk,guia=numero_guia,fecha=fecha.isoformat(),lineas=lineas)
    old = t._retry(exp,clave,'REPUESTOS_ENVIADOS',payload)
    if old: return EnvioRepuestos.objects.get(pk=old)
    if obj.envios.filter(numero_guia=numero_guia.strip()).exists():
        raise ValidationError('Esta guía ya se registró en la solicitud; no se duplica el envío.')
    if not numero_guia.strip() or not isinstance(lineas,list) or not 1 <= len(lineas) <= 500:
        raise ValidationError('Número de guía y al menos una cantidad enviada obligatorios.')
    filas=[]; ids=set()
    for fila in lineas:
        if not isinstance(fila,dict): raise ValidationError('Línea de envío inválida.')
        adq = obj.adquisiciones.filter(pk=fila.get('adquisicion'),autorizacion=auth).first()
        if not adq or adq.pk in ids:
            raise ValidationError('Adquisición ajena, duplicada o autorización sustituida.')
        n = o._cantidad(fila.get('cantidad'))
        if n > disponible(adq): raise ValidationError('La cantidad enviada supera la adquisición disponible.')
        ids.add(adq.pk)
        filas.append(dict(adquisicion=adq.pk,pieza=adq.pieza_id,codigo=adq.pieza.numero_parte,
            descripcion=adq.pieza.descripcion,cantidad=str(n),unidad=adq.unidad,proveedor=adq.proveedor))
    snap=dict(numero=exp.numero,cliente=exp.recepcion.snapshot,solicitud=obj.pk,version_solicitud=obj.version,
        solicitud_sha=obj.huella,
        guia=numero_guia.strip(),fecha=fecha.isoformat(),responsable=usuario.username,lineas=filas)
    from .flujo_pdf import guia_repuestos
    archivo = ContentFile(guia_repuestos(snap),name=f'{exp.numero}-repuestos-{clave}.pdf');archivo.content_type='application/pdf'
    doc=t.guardar_archivo(usuario=usuario,empresa=empresa,proyecto=exp.registro.equipo.proyecto,
        equipo=exp.registro.equipo,archivo=archivo,categoria='OTROS')
    result=t._save(EnvioRepuestos(expediente=exp,autor=usuario,clave=clave,solicitud=obj,fecha=fecha,
        numero_guia=numero_guia.strip(),snapshot=snap,documento=doc,hash_sha256=doc.hash_sha256))
    for fila in filas:
        t._save(DetalleEnvio(envio=result,adquisicion_id=fila['adquisicion'],cantidad=fila['cantidad'],unidad=fila['unidad']))
    t._event(exp,usuario,clave,'REPUESTOS_ENVIADOS',payload,result.pk)
    return result


@transaction.atomic
def confirmar_envio(*,usuario,empresa,envio_id,fecha,lineas,clave,observaciones=''):
    envio=EnvioRepuestos.objects.get(pk=envio_id)
    obj, exp=solicitud(usuario,empresa,envio.solicitud_id,{'TALLER'},True)
    vigente(obj); o._fecha(fecha)
    payload=dict(envio=envio.pk,fecha=fecha.isoformat(),lineas=lineas,observaciones=observaciones)
    old=t._retry(exp,clave,'ENVIO_RECIBIDO_TALLER',payload)
    if old: return ConfirmacionEnvio.objects.get(pk=old)
    if ConfirmacionEnvio.objects.filter(envio=envio).exists(): raise ValidationError('El envío ya fue confirmado; su recepción es histórica.')
    t.documento_valido(envio.documento,empresa)
    if envio.documento.hash_sha256 != envio.hash_sha256: raise ValidationError('Guía alterada.')
    detalles={d.pk:d for d in envio.lineas.select_related('adquisicion__pieza')}
    try:
        ids=[int(f['detalle']) for f in lineas]
    except (ValueError,KeyError,TypeError): raise ValidationError('Líneas de recepción inválidas.') from None
    if len(ids)!=len(set(ids)) or set(ids)!=set(detalles):
        raise ValidationError('Confirme todas las líneas de este envío, sin duplicados ni líneas ajenas.')
    result=t._save(ConfirmacionEnvio(expediente=exp,autor=usuario,clave=clave,envio=envio,fecha=fecha,observaciones=observaciones))
    for fila in lineas:
        det=detalles[int(fila['detalle'])]; adq=det.adquisicion
        try: n=Decimal(str(fila['cantidad']))
        except (InvalidOperation,KeyError): raise ValidationError('Cantidad recibida inválida.') from None
        if not n.is_finite() or n<0: raise ValidationError('Cantidad recibida no negativa obligatoria.')
        if n: n=o._cantidad(n)
        diferencia=str(fila.get('discrepancia','')).strip()
        if n!=det.cantidad and not diferencia:
            raise ValidationError('Documente faltantes, excedentes o diferencias antes de confirmar.')
        recepcion=None
        if n:
            recepcion=o.recibir_repuesto(usuario=usuario,empresa=empresa,expediente_id=exp.pk,
                clave=uuid.uuid5(uuid.UUID(str(clave)),str(det.pk)), datos=dict(pieza_id=adq.pieza_id,
                procedencia=adq.proveedor,entregado_por=envio.autor.username,numero_parte=adq.pieza.numero_parte,
                descripcion=adq.pieza.descripcion,cantidad=str(n),unidad=det.unidad,fecha=fecha,
                guia=envio.numero_guia,discrepancia=diferencia or observaciones))
        t._save(RecepcionLineaEnvio(confirmacion=result,detalle=det,recepcion=recepcion,cantidad=n,discrepancia=diferencia))
    t._event(exp,usuario,clave,'ENVIO_RECIBIDO_TALLER',payload,result.pk)
    return result


def snapshot_final(exp):
    """Optional additive section. Old reports with no request remain byte-for-byte versioned."""
    solicitudes=list(SolicitudRepuestos.objects.filter(expediente=exp).order_by('version'))
    if not solicitudes: return None
    rows=[]
    for obj in solicitudes:
        envios=[]
        for envio in obj.envios.select_related('documento').order_by('pk'):
            t.documento_valido(envio.documento,exp.empresa)
            if envio.documento.hash_sha256 != envio.hash_sha256:
                raise ValidationError('La guía no coincide con su SHA-256 original.')
            confirmacion=ConfirmacionEnvio.objects.filter(envio=envio).first()
            envios.append(dict(id=envio.pk,guia=envio.numero_guia,fecha=envio.fecha.isoformat(),hash=envio.hash_sha256,
                documento=envio.documento_id,lineas=envio.snapshot['lineas'],
                recibido=confirmacion.fecha.isoformat() if confirmacion else None,
                diferencias=list(confirmacion.lineas.order_by('pk').values('detalle_id','recepcion_id','cantidad','discrepancia')) if confirmacion else []))
        for compra in obj.adquisiciones.select_related('documento'):
            if compra.documento_id: t.documento_valido(compra.documento,exp.empresa)
        rows.append(dict(id=obj.pk,version=obj.version,huella=obj.huella,solicitud=obj.snapshot,
            adquisiciones=[dict(id=a.pk,pieza=a.pieza_id,cantidad=str(a.cantidad),unidad=a.unidad,proveedor=a.proveedor,
                referencia=a.referencia,fecha=a.fecha.isoformat(),autorizacion=a.autorizacion_id,
                documento=a.documento_id,hash=a.documento.hash_sha256 if a.documento_id else None)
                for a in obj.adquisiciones.select_related('documento').order_by('pk')], envios=envios))
    import json
    return json.loads(json.dumps(rows,default=str))


@reintentar_deadlock
def _reservar_final(cal,corregir):
    """Transacción breve: reserva (o recupera por clave) el informe final. Idempotente: la clave fija la reserva."""
    from . import cierre_services as cierre
    with transaction.atomic():
        exp=cierre.expediente(cal.tecnico,cal.expediente.empresa,cal.expediente_id,{'TALLER'},True)
        key=uuid.uuid5(uuid.NAMESPACE_URL,f'masiscam:final:calibracion:{cal.pk}')
        em=exp.informes_finales.filter(clave=key).first()
        if corregir:
            # ADMINISTRADOR observó el informe: TALLER prepara una versión nueva (la observada se conserva); reintentos reutilizan la misma reserva.
            previo=exp.informes_finales.order_by('-version').first()
            if not previo or previo.estado!='OBSERVADO': raise ValidationError('Solo se prepara una nueva versión después de una observación de ADMINISTRADOR.')
            key=uuid.uuid5(uuid.NAMESPACE_URL,f'masiscam:final:calibracion:{cal.pk}:version:{previo.version+1}')
            em=exp.informes_finales.filter(clave=key).first()
            if not em:
                em=cierre.reservar(usuario=cal.tecnico,empresa=exp.empresa,expediente_id=exp.pk,clave=key,nueva_version=True,
                    motivo='Corrección tras la observación de ADMINISTRADOR: '+previo.revision.motivo)
        elif not em:
            prev=exp.informes_finales.order_by('-version').first()
            nueva=bool(prev and prev.huella!=t._digest(cierre.snapshot(exp,cierre.formato(prev))))   # un informe histórico se compara en su propio formato
            em=cierre.reservar(usuario=cal.tecnico,empresa=exp.empresa,expediente_id=exp.pk,
                clave=key,nueva_version=nueva,motivo='Fuentes aprobadas actualizadas tras revisión de calibración' if nueva else '')
        return em


@reintentar_deadlock
def _auditar_final(cal,em):
    """Transacción breve: una sola auditoría de generación automática por informe (verifica antes de escribir)."""
    from .models import Auditoria
    with transaction.atomic():
        exp=em.expediente
        if not Auditoria.objects.filter(expediente=exp,accion='FINAL_GENERACION_AUTOMATICA',detalle__informe=em.pk).exists():
            decision=getattr(cal,'decision',None)
            evento(exp,decision.responsable if decision else cal.tecnico,'FINAL_GENERACION_AUTOMATICA',informe=em.pk,
                calibracion=cal.pk,aprobacion=decision.pk if decision else None,responsable_datos=cal.tecnico_id,
                automatica=True)


def generar_final_automatico(calibracion_id, propagar=False, corregir=False):
    """Reserva → PDF → auditoría en transacciones separadas y breves.

    Antes todo ocurría en una sola transacción que mantenía bloqueados el expediente y el equipo mientras se construía el PDF
    (y chocaba con la sincronización de Drive). Ahora el PDF se construye sin transacción abierta y cada fase es idempotente:
    un reintento reutiliza la reserva (misma clave) y ``cierre.generar`` devuelve el documento ya guardado.
    """
    from .models import Calibracion
    from . import cierre_services as cierre
    cal=Calibracion.objects.select_related('expediente__empresa','tecnico').get(pk=calibracion_id)
    if not SolicitudRepuestos.objects.filter(diagnostico_id=cal.diagnostico_id).exists(): return
    try:
        em=_reservar_final(cal,corregir)
        cierre.generar(em.pk)
        em=type(em).objects.select_related('expediente').get(pk=em.pk)
        _auditar_final(cal,em)
        return em
    except Exception as error:
        if propagar:
            if isinstance(error,(ValidationError,PermissionDenied)): raise
            import logging,uuid as _uuid
            seguimiento=_uuid.uuid4().hex[:12]
            logging.getLogger(__name__).exception('Fallo al generar el informe final, calibración %s (seguimiento %s)',cal.pk,seguimiento)
            raise ValidationError(f'No se pudo generar el PDF. Las fuentes y aprobaciones se conservan; puede reintentar la generación. Código de seguimiento: {seguimiento}.') from error
        # Approval stays valid even if generation needs retry; the wizard exposes the blocker.
        import logging
        logging.getLogger(__name__).exception('Informe automático pendiente de reintento, calibración %s',cal.pk)


def decorar(pasos):
    """Color único por estado para todos los steppers (TALLER, OFICINA y ADMINISTRADOR)."""
    clases={'Listo':'ok','Aprobado':'ok','En proceso':'proceso','Pendiente':'pendiente','Bloqueado':'bloqueado'}
    for p in pasos: p['clase']=clases.get(p['estado'],'pendiente')
    return pasos


def resumen(exp, usuario):
    """Five visible steps and one next action; all writes still reauthorize."""
    from django.urls import reverse
    from django.conf import settings
    from .models import Inspeccion, Calibracion, InformeFinal, ActividadReparacion, CierreExpediente
    from . import calibracion_services as c, cierre_services as cierre
    role=t.autorizar_tecnica(usuario,exp.empresa,expediente=exp).rol
    ins=Inspeccion.objects.filter(expediente=exp).order_by('-revision').first()
    diag=Diagnostico.objects.filter(expediente=exp).order_by('-revision').first()
    sol=SolicitudRepuestos.objects.filter(diagnostico=diag).first() if diag else None
    prop=o.PropuestaComercial.objects.filter(expediente=exp).order_by('-version').first()
    cal=Calibracion.objects.filter(expediente=exp).order_by('-revision').first()
    informe=InformeFinal.objects.filter(expediente=exp).order_by('-version').first()
    pasos=[dict(nombre=n,estado='Pendiente') for n in ['Registrar equipo','Seleccionar piezas','Oficina cotiza y envía','Taller repara','Generar informe']]
    pasos[0]['estado']='Listo'
    accion=None; mensaje=''; paso=2; bloqueo=False
    def action(texto,op=None,url=None): return dict(texto=texto,op=op,url=url)
    if role != 'TALLER' and not hasattr(exp.recepcion,'confirmacion') and not sol:
        mensaje='Completa la recepción y la guía de ingreso para iniciar el trabajo técnico.'
        if not exp.recepcion.evidencias.filter(tipo='FOTO').exists():
            mensaje='Para confirmar la recepción, adjunta una fotografía general del equipo'
        if role=='TALLER': accion=action('Completar recepción',url=reverse('masiscam:expediente_detalle',args=[exp.pk]))
    elif not ins:
        mensaje='Trabaja con las piezas del plano aplicable (PDF con marcadores) para seleccionarlas. No se solicitan reparaciones ni calibraciones en esta etapa.'
        if role=='TALLER': accion=action('Seleccionar piezas',op='inspeccion')
    elif not ins.enviado_en and not sol:
        mensaje='Selecciona las piezas y completa y envía la inspección antes de validar el diagnóstico.'
        if role=='TALLER' and not diag:
            accion=action('Continuar a selección de piezas',op='diagnostico')
        elif role=='TALLER' and diag and not sol:
            accion=action('Continuar a selección de piezas',op='diagnostico')
    elif not diag:
        mensaje='Prepara la selección de piezas sobre un plano aplicable o mediante registro manual.'
        if role=='TALLER': accion=action('Seleccionar piezas',op='diagnostico')
    elif not sol and not diag.enviado_en:
        mensaje='Completa y valida el diagnóstico antes de enviar las piezas a OFICINA.'
    elif not sol:
        mensaje='El diagnóstico está enviado. Puedes entregar a OFICINA su listado congelado sin duplicar piezas.'
        if role=='TALLER' and diag.piezas.exists(): accion=action('Enviar solicitud de repuestos a oficina',op='solicitud')
        elif role=='ADMIN': accion=action('Revisar diagnóstico',url=reverse('masiscam:tecnica_revision',args=['DIAGNOSTICO',diag.pk])+'?flujo=1')
        else: mensaje='Diagnóstico sin solicitud de repuestos. Conserva su flujo técnico existente.'
    elif not settings.MASISCAM_OPERACION_LOCAL:
        paso=3; pasos[1]['estado']='Listo'; bloqueo=True
        mensaje='OFICINA puede preparar la cotización y enviarla a ADMINISTRADOR. Las operaciones posteriores permanecen deshabilitadas y conservan sus aprobaciones obligatorias.'
    else:
        paso=3; pasos[1]['estado']='Listo'
        try: vigente(sol)
        except ValidationError as error: mensaje='; '.join(error.messages); bloqueo=True
        if not mensaje and (not prop or prop.diagnostico_id!=diag.pk):
            mensaje='OFICINA prepara la cotización a partir de las piezas solicitadas, sin reescribirlas.'
            if role=='OFICINA': accion=action('Preparar cotización',op='cotizar')
        elif not mensaje and not o._propuesta_vigente(prop):
            mensaje='ADMINISTRADOR debe revisar conjuntamente el diagnóstico y la cotización.'
            bloqueo=True
            if role=='ADMIN':accion=action('Revisar expediente',url=reverse('masiscam:flujo_detalle',args=[exp.pk])+'#decision-administrativa')
        elif not mensaje:
            try: autorizacion(sol); auth=True
            except ValidationError as error: auth=False; mensaje='; '.join(error.messages)
            if not auth:
                bloqueo=True   # la autorización comercial es la aprobación conjunta de ADMINISTRADOR; no se pide otra al cliente
            else:
                paso=4; pasos[2]['estado']='Listo'
                estado=o.estado(exp)
                url_mant=reverse('masiscam:operacion_operar',args=[exp.pk,'mantenimiento'])+'?flujo=1'
                if estado!='REPARACION_FINALIZADA':
                    mensaje='TALLER debe registrar el mantenimiento autorizado.'
                    if role=='TALLER':
                        mensaje='Registra el mantenimiento. Al finalizarlo se habilita la calibración.'
                        if estado=='OBSERVADO': mensaje='ADMINISTRADOR observó el mantenimiento. Corrígelo y finalízalo de nuevo.'
                        accion=action('Registrar mantenimiento',url=url_mant)
                elif not settings.MASISCAM_CALIBRACION_LOCAL:
                    mensaje='El responsable del sistema debe habilitar la calibración.'
                    bloqueo=True
                elif not cal:
                    mensaje='Mantenimiento finalizado. TALLER debe registrar la hoja de calibración; no requiere aprobación de ADMINISTRADOR.'
                    if role=='TALLER':
                        mensaje='Mantenimiento finalizado. Registra la hoja de calibración: la generas tú, sin aprobación de ADMINISTRADOR.'
                        accion=action('Registrar calibración',url=reverse('masiscam:calibracion_expediente',args=[exp.pk])+'?flujo=1')
                elif cal.estado not in {'APROBADA','FINALIZADA'} or (cal.estado=='FINALIZADA' and not c.pdf_generado(cal)):
                    if cal.estado=='PENDIENTE_REVISION':
                        mensaje='Calibración con protocolo enviada. ADMINISTRADOR debe hacer su revisión técnica independiente.'
                        if role=='ADMIN': accion=action('Revisar calibración',url=reverse('masiscam:calibracion_revision',args=[cal.pk])+'?flujo=1')
                    elif cal.estado in {'OBSERVADA','RECHAZADA'}:
                        mensaje='La calibración fue '+('observada' if cal.estado=='OBSERVADA' else 'rechazada')+'. TALLER abre una nueva revisión de la hoja.'
                        if role=='TALLER': accion=action('Registrar calibración',url=reverse('masiscam:calibracion_expediente',args=[exp.pk])+'?flujo=1')
                    elif cal.estado=='FINALIZADA':
                        mensaje='La hoja de calibración está finalizada; falta generar su PDF (tercer documento del expediente).'
                        if role=='TALLER': accion=action('Generar hoja de calibración',url=reverse('masiscam:calibracion_revision',args=[cal.pk])+'?flujo=1')
                    else:
                        mensaje='Completa la hoja de calibración y genera el PDF. No requiere aprobación de ADMINISTRADOR.'
                        if role=='TALLER': accion=action('Registrar calibración',url=reverse('masiscam:calibracion_revision',args=[cal.pk])+'?flujo=1')
                else:
                    paso=5; pasos[3]['estado']='Listo'
                    mensaje=('La hoja de calibración está generada; el informe final la incorpora como tercer documento y se genera automáticamente.'
                        if cal.estado=='FINALIZADA' else 'El informe PDF se genera con las fuentes aprobadas y conserva su revisión final independiente.')
                    if not settings.MASISCAM_CIERRE_LOCAL:
                        mensaje='El responsable del sistema debe habilitar la generación del informe final. Las fuentes y aprobaciones se conservan.'
                        bloqueo=True
                    elif not informe and role in {'TALLER', 'OFICINA'}: accion=action('Generar informe final',op='final')
                    elif informe and informe.estado=='OBSERVADO' and role in {'TALLER', 'OFICINA'}:
                        mensaje='ADMINISTRADOR observó el informe final: '+(informe.revision.motivo if hasattr(informe,'revision') else '')+' Prepara una nueva versión.'
                        accion=action('Preparar nueva versión del informe',op='final')
                    elif informe:
                        if informe.documento_id: pasos[4]['estado']='Listo'
                        if informe.estado=='PENDIENTE_REVISION' and role=='ADMIN': accion=action('Revisar informe final',url=reverse('masiscam:cierre_detalle',args=[exp.pk])+'?flujo=1')
                        elif informe.estado=='APROBADO' and role=='ADMIN': accion=action('Revisar cierre administrativo',url=reverse('masiscam:cierre_detalle',args=[exp.pk])+'?flujo=1')
                        elif role in {'TALLER', 'OFICINA'}: accion=action('Descargar informe final',url=reverse('masiscam:cierre_documento',args=[exp.pk,informe.pk])) if informe.documento_id else action('Reintentar generación del informe',op='final')
    if pasos[paso-1]['estado']!='Listo': pasos[paso-1]['estado']='Bloqueado' if bloqueo else ('En proceso' if accion else 'Pendiente')
    # Aprobación conjunta de ADMINISTRADOR vigente: único requisito comercial; habilita las etapas de TALLER.
    try: aprobado=bool(sol and o.autorizacion_vigente(exp))
    except ValidationError: aprobado=False
    despues=''; secuencia=[]
    if aprobado:
        pasos[2]['estado']='Aprobado'
        if o.estado(exp)=='REPARACION_FINALIZADA': pasos[3]['estado']='Aprobado'
        elif settings.MASISCAM_OPERACION_LOCAL:   # ya se puede (o se está) reparando: la etapa 4 es la accesible
            paso=max(paso,4)
            if pasos[3]['estado'] not in {'Listo','Aprobado'}: pasos[3]['estado']='En proceso'
        if role=='TALLER':
            secuencia=secuencia_taller(exp,prop,cal,informe)
    cerrado=CierreExpediente.objects.filter(expediente_id=exp.pk).first()
    if cerrado:
        accion=action('Registrar nuevo mantenimiento',url=reverse('masiscam:recepcion_crear')+f'?equipo={exp.registro.equipo_id}') if role=='TALLER' else action('Descargar informe final',url=reverse('masiscam:cierre_documento',args=[exp.pk,cerrado.informe_id]))
        mensaje='Mantenimiento cerrado. Consulta de documentos e historial.'
        for p in pasos: p['estado']='Listo'
        despues=''; secuencia=[]
    decorar(pasos)
    return dict(pasos=pasos,paso=paso,accion=accion,mensaje=mensaje,bloqueo=bloqueo,
        inspeccion=ins,diagnostico=diag,solicitud=sol,propuesta=prop,calibracion=cal,informe=informe,rol=role,
        aprobado_admin=aprobado,despues=despues,secuencia=secuencia)


def responsables_admin(exp):
    """ADMINISTRADORES activos de la empresa que pueden actuar, con su contacto interno."""
    from .models import RolMasiscam
    filas=RolMasiscam.objects.filter(rol='ADMIN',activo=True,perfil__activo=True,perfil__empresa=exp.empresa,perfil__user__is_active=True
        ).select_related('perfil__user').order_by('perfil__user__username')
    return [dict(nombre=r.perfil.user.get_full_name() or r.perfil.user.username,correo=r.perfil.user.email) for r in filas]


def secuencia_taller(exp,prop,cal,informe):
    """Las tres acciones de TALLER con su estado (Disponible / En proceso / Finalizado) y, si espera a ADMINISTRADOR, quién debe actuar."""
    from django.urls import reverse
    from django.conf import settings
    from .models import ActividadReparacion
    mant=o.estado(exp)
    hay_actividad=ActividadReparacion.objects.filter(expediente=exp).exists()
    mant_hecho=mant=='REPARACION_FINALIZADA'
    from . import calibracion_services as c
    cal_hecha=bool(cal and (cal.estado=='APROBADA' or (cal.estado=='FINALIZADA' and c.pdf_generado(cal))))
    cal_sin_pdf=bool(cal and cal.estado=='FINALIZADA' and not cal_hecha)
    cal_enviada=bool(cal and cal.enviado_en and cal.estado=='PENDIENTE_REVISION')
    cal_obs=bool(cal and cal.estado in {'OBSERVADA','RECHAZADA'})
    informe_hecho=bool(informe and informe.documento_id and informe.estado!='OBSERVADO')
    acceso_cal=None
    if settings.MASISCAM_CALIBRACION_LOCAL:
        acceso_cal=(reverse('masiscam:calibracion_revision',args=[cal.pk]) if cal else reverse('masiscam:calibracion_expediente',args=[exp.pk]))+'?flujo=1'
    acceso_mant=reverse('masiscam:operacion_operar',args=[exp.pk,'mantenimiento'])+'?flujo=1' if settings.MASISCAM_OPERACION_LOCAL else None
    etapas=[dict(texto='Registrar mantenimiento',url=acceso_mant,
        estado='Finalizado' if mant_hecho else ('En proceso' if hay_actividad else 'Disponible'),
        detalle='Autorizado por ADMINISTRADOR; no requiere otra aprobación.' if mant_hecho else '')]
    if cal_hecha: estado,detalle='Finalizado',('Hoja generada por TALLER: tercer documento del expediente.' if cal.estado=='FINALIZADA' else 'Aprobada por la revisión técnica independiente.')
    elif cal_sin_pdf: estado,detalle='En proceso','Hoja finalizada: falta generar su PDF.'
    elif cal_enviada: estado,detalle='En proceso','Calibración con protocolo enviada: espera la revisión técnica independiente de ADMINISTRADOR.'
    elif cal_obs: estado,detalle='En proceso','Observada: abre una nueva revisión de la hoja.'
    elif cal: estado,detalle='En proceso','Completa la hoja y genera el PDF; no requiere aprobación de ADMINISTRADOR.'
    elif mant_hecho: estado,detalle='Disponible','La generas tú: no requiere aprobación de ADMINISTRADOR.'
    else: estado,detalle='No disponible','Se habilita al finalizar el mantenimiento.'
    etapas.append(dict(texto='Registrar calibración',url=acceso_cal,estado=estado,detalle=detalle,
        espera_admin=cal_enviada))
    if informe_hecho:
        revision={'PENDIENTE_REVISION':'Generado: espera la revisión de ADMINISTRADOR.','APROBADO':'Generado y aprobado: espera el cierre administrativo.',
            'OBSERVADO':'Observado por ADMINISTRADOR.','FINALIZADO':'Cerrado.'}.get(informe.estado,'')
        etapas.append(dict(texto='Generar informe final',url=None,estado='Finalizado',detalle=revision,espera_admin=informe.estado in {'PENDIENTE_REVISION','APROBADO'}))
    elif informe and informe.estado=='OBSERVADO': etapas.append(dict(texto='Generar informe final',url=None,estado='En proceso',detalle='Observado por ADMINISTRADOR: prepara una nueva versión.'))
    elif informe: etapas.append(dict(texto='Generar informe final',url=None,estado='En proceso',detalle='Generación en curso; puedes reintentarla.'))
    elif cal_hecha: etapas.append(dict(texto='Generar informe final',url=None,estado='Disponible',detalle='Se genera con diagnóstico, trabajos, fotografías y la hoja de calibración.'))
    else: etapas.append(dict(texto='Generar informe final',url=None,estado='No disponible',detalle='Se habilita cuando la hoja de calibración está generada.'))
    clases={'Finalizado':'ok','En proceso':'proceso','Disponible':'disponible','No disponible':'pendiente'}
    contactos=None
    for n,e in enumerate(etapas,1):
        e.update(numero=n,clase=clases[e['estado']])
        if e.get('espera_admin'):
            if contactos is None: contactos=responsables_admin(exp)
            e['responsables']=[dict(nombre=r['nombre'],correo=r['correo'],
                mailto=(f"mailto:{r['correo']}?subject="+quote(f"{exp.numero}: {e['texto']} pendiente de ADMINISTRADOR")) if r['correo'] else '') for r in contactos]
    return etapas
