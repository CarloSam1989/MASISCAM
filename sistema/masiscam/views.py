from .access import paginar_listado
from base64 import b64encode
from io import BytesIO
import mimetypes

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError, SuspiciousFileOperation
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Prefetch
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST, require_http_methods


from .drive_documents import EquipoDriveDocuments, DocumentUnavailable
from .access import clientes_autorizados, EquipoNoAsignado, masiscam_access_required, permiso_masiscam_required, tiene_permiso
from .forms import ClienteForm, DocumentoForm, EquipoForm, FichaEquipoForm, ProyectoForm, VisibilidadProyectoForm, RegistroEquipoForm, RegistroArchivosForm, RegistroFechaForm, datos_cliente
from .models import ArchivoRegistro, Cliente, Auditoria, Documento, Equipo, Proyecto, RegistroEquipo, RolMasiscam
from .registro_archivos import registrar_archivos, subir_archivos, encolar_revision, sincronizar_archivo
from .registro_orden import renumerar, sincronizar_grupo
from accounts.models import Empresa, Perfil
from .services import GoogleDriveService, auditar, encolar_carpeta_registro, encolar_drive
from .tasks import crear_carpeta_proyecto, sincronizar_documento


def _proyecto(request, pk):
    documentos = Documento.objects.filter(evidencias_tecnicas__isnull=True,
        referencias_tecnicas__isnull=True, informe_tecnico__isnull=True,
        evidencias_operativas__isnull=True, emision_operativa__isnull=True,
        plantillas_calibracion__isnull=True,evidencias_calibracion__isnull=True,informe_calibracion__isnull=True,informe_final__isnull=True).distinct()
    from .access import puede_auditar_inactivos
    if not puede_auditar_inactivos(request):
        documentos=documentos.exclude(equipo__estado='INACTIVO')
    return get_object_or_404(Proyecto.objects.prefetch_related(Prefetch('equipos',queryset=_equipos_autorizados(request)),
        Prefetch("documentos", queryset=documentos)), pk=pk, empresa=request.empresa_activa)


def _contexto_permisos(request):
    return {"puede_ver_carpeta_producto": not request.cliente_usuario and (request.user.is_superuser or request.rol_masiscam.rol == RolMasiscam.Rol.ADMINISTRADOR), **{f"puede_{p}": tiene_permiso(request, p) for p in ("crear", "editar", "archivar", "equipos", "documentos", "reemplazar", "qr", "visibilidad", "historial", "usuarios", "clientes_crear", "clientes_editar", "equipos_crear")}}


def _equipos_autorizados(request):
    equipos = Equipo.objects.filter(proyecto__empresa=request.empresa_activa)
    from .access import puede_auditar_inactivos
    if not puede_auditar_inactivos(request):
        equipos=equipos.exclude(estado='INACTIVO')
    if request.rol_masiscam and request.rol_masiscam.rol == "TALLER":
        from .access import equipos_taller
        equipos = equipos_taller(usuario=request.user, empresa=request.empresa_activa)
    if request.cliente_usuario:
        equipos = equipos.filter(cliente=request.cliente_usuario, cliente__empresa=request.empresa_activa,
                                 estado=Equipo.Estado.ACTIVO)
    return equipos.select_related("cliente", "proyecto")


def _comprobar_equipo_cliente(request, equipo):
    if request.cliente_usuario and (equipo.cliente_id != request.cliente_usuario.pk
            or equipo.proyecto.empresa_id != request.cliente_usuario.empresa_id
            or equipo.cliente.empresa_id != request.empresa_activa.pk):
        raise EquipoNoAsignado("Este equipo no está asignado a su cliente.")
    return equipo


def _documentos_cliente(request):
    return Documento.objects.filter(
        proyecto__empresa=request.empresa_activa,
        equipo__in=_equipos_autorizados(request),
        publico=True, estado_sincronizacion=Documento.Sincronizacion.SINCRONIZADO,
    )


@require_GET
@masiscam_access_required
def cliente_productos(request):
    if not request.cliente_usuario:
        return redirect("masiscam:dashboard")
    return _listado_cliente(request)


def _listado_cliente(request, codigo=None):
    propios = _equipos_autorizados(request)
    equipos = propios.filter(tipo_producto=codigo) if codigo else propios
    q = request.GET.get("q", "").strip()
    if q:
        equipos = equipos.filter(Q(nombre__icontains=q) | Q(numero_serie__icontains=q) | Q(ratio__icontains=q))
    return render(request, "masiscam/cliente_productos.html", {
        "equipos": equipos, "q": q,
        "productos": _productos(propios),
        "producto_codigo": codigo,
        "producto_nombre": dict(Equipo.TipoProducto.choices).get(codigo, ""),
    })


def _es_modal(request):
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _respuesta_formulario_modal(request, template, contexto, form, status=200):
    if _es_modal(request):
        html = render_to_string(template, contexto, request=request)
        return JsonResponse({"success": False, "html": html}, status=status)
    return render(request, template, contexto, status=status)


def _productos(equipos, cliente=None):
    conteos = dict(equipos.order_by().values("tipo_producto").annotate(total=Count("pk")).values_list("tipo_producto", "total"))
    return [
        {"codigo": codigo, "nombre": nombre, "total": conteos.get(codigo, 0),
         "url": reverse("masiscam:producto_listado", args=[codigo.lower()]) + (f"?cliente={cliente.pk}" if cliente else "")}
        for codigo, nombre in Equipo.TipoProducto.choices
        if cliente is None or conteos.get(codigo, 0)
    ]


@masiscam_access_required
def dashboard(request):
    if request.rol_masiscam and request.rol_masiscam.rol == 'OFICINA':
        return redirect('masiscam:oficina_inicio')
    if request.rol_masiscam and request.rol_masiscam.rol == "TALLER":
        return redirect("masiscam:taller_inicio")
    if request.cliente_usuario:
        return _listado_cliente(request)
    productos = _productos(Equipo.objects.filter(proyecto__empresa=request.empresa_activa))
    return render(request, "masiscam/dashboard.html", {"productos": productos})

@require_http_methods(["GET", "POST"])
@masiscam_access_required
def producto_listado(request, tipo):
    codigo = tipo.upper()
    nombre = dict(Equipo.TipoProducto.choices).get(codigo)
    if nombre is None:
        raise Http404
    if request.cliente_usuario:
        return _listado_cliente(request, codigo)
    base = Equipo.objects.filter(proyecto__empresa=request.empresa_activa, tipo_producto=codigo)
    if request.rol_masiscam and request.rol_masiscam.rol == "TALLER":
        if codigo != "REDUCTOR":
            raise PermissionDenied
        # TALLER solo ve el listado de los equipos que él registró (nunca los de otros ni los de otra empresa).
        from .access import equipos_taller
        base = base.filter(pk__in=equipos_taller(usuario=request.user, empresa=request.empresa_activa).values("pk"))
    from .access import puede_auditar_inactivos
    if not puede_auditar_inactivos(request):
        base=base.exclude(estado='INACTIVO')
    if request.method == "POST":
        if not tiene_permiso(request, "archivar"):
            raise PermissionDenied
        estado = request.POST.get("estado")
        equipo_id = request.POST.get("equipo_id", "")
        if estado not in {Equipo.Estado.ACTIVO, Equipo.Estado.INACTIVO} or not equipo_id.isdecimal() or len(equipo_id) > 18:
            return HttpResponse("Solicitud no valida", status=400)
        with transaction.atomic():
            equipo = get_object_or_404(base.select_for_update(of=("self",),no_key=True), pk=int(equipo_id))
            anterior=equipo.estado
            base.filter(pk=equipo.pk).update(estado=estado)
            if anterior!=estado:
                auditar(empresa=request.empresa_activa,usuario=request.user,accion='EQUIPO_ESTADO_CAMBIADO',
                    objeto=equipo,proyecto=equipo.proyecto,detalle={'anterior':anterior,'estado':estado})
        return redirect(request.get_full_path())
    cliente = None
    cliente_id = request.GET.get("cliente", "").strip()
    clientes = clientes_autorizados(usuario=request.user, empresa=request.empresa_activa)
    if cliente_id:
        if not cliente_id.isascii() or not cliente_id.isdecimal() or len(cliente_id) > 18:
            raise Http404
        cliente = get_object_or_404(clientes, pk=int(cliente_id))
        base = base.filter(cliente=cliente)
    equipos = base.select_related("proyecto", "cliente")
    q = request.GET.get("q", "").strip()
    if q:
        equipos = equipos.filter(
            Q(cliente__razon_social__icontains=q) | Q(cliente__nombre_comercial__icontains=q) | Q(cliente__ruc__icontains=q)
            | Q(cliente__isnull=True, proyecto__razon_social__icontains=q)
            | Q(proyecto__nombre__icontains=q) | Q(ubicacion__icontains=q)
            | Q(sector__icontains=q) | Q(nombre__icontains=q) | Q(marca__icontains=q)
            | Q(modelo__icontains=q) | Q(numero_serie__icontains=q)
        )
    pagina=paginar_listado(request,equipos,{'nombre':'Equipo','proyecto__nombre':'Proyecto','ubicacion':'Ubicacion','sector':'Sector','marca':'Marca','modelo':'Modelo','numero_serie':'Serie','estado':'Estado'})
    contexto = {"equipos": pagina, "pagina":pagina, "q": q, "producto_nombre": nombre, "producto_codigo": codigo, "producto_singular": Equipo(tipo_producto=codigo).producto_singular, "cliente_seleccionado": cliente, "clientes": clientes,
                "total": base.count(), "activos": base.filter(estado=Equipo.Estado.ACTIVO).count(),
                "inactivos": base.filter(estado=Equipo.Estado.INACTIVO).count()}
    contexto.update(_contexto_permisos(request))
    return render(request, "masiscam/producto_listado.html", contexto)


@masiscam_access_required
def clientes(request):
    q = request.GET.get("q", "").strip()
    clientes_qs = clientes_autorizados(usuario=request.user, empresa=request.empresa_activa)
    if request.GET.get("formato") == "json":
        ruc = request.GET.get("ruc", "").strip()[:20]
        encontrados = clientes_qs.filter(ruc__startswith=ruc).order_by("ruc")[:10] if ruc else []
        return JsonResponse({"clientes": [datos_cliente(cliente) for cliente in encontrados]})
    if q:
        clientes_qs = clientes_qs.filter(Q(nombre_comercial__icontains=q) | Q(razon_social__icontains=q) | Q(ruc__icontains=q) | Q(correo__icontains=q) | Q(telefono__icontains=q))
    contexto = {"pagina": paginar_listado(request,clientes_qs,{'nombre_comercial':'Cliente','ruc':'RUC','razon_social':'Razon social','correo':'Correo','telefono':'Telefono'}), "q": q}
    contexto.update(_contexto_permisos(request))
    return render(request, "masiscam/clientes.html", contexto)


@masiscam_access_required
def cliente_detalle(request, pk):
    cliente = get_object_or_404(clientes_autorizados(usuario=request.user, empresa=request.empresa_activa), pk=pk)
    contexto = {"cliente": cliente, "productos": _productos(_equipos_autorizados(request).filter(cliente=cliente), cliente),
                "acceso_cliente": RolMasiscam.objects.filter(cliente=cliente).select_related("perfil__user").first()}
    contexto.update(_contexto_permisos(request))
    return render(request, "masiscam/cliente_detalle.html", contexto)


@require_POST
@permiso_masiscam_required("usuarios")
def cliente_usuario_crear(request, pk):
    raise PermissionDenied("Solo se asignan ADMINISTRADOR, TALLER y OFICINA desde Usuarios.")


def _cliente_formulario(request, cliente=None):
    if not tiene_permiso(request, "clientes_editar" if cliente else "clientes_crear"):
        raise PermissionDenied("El rol no permite modificar clientes.")
    modal = _es_modal(request)
    respuesta_json = "application/json" in request.headers.get("Accept", "") and not modal
    if respuesta_json and request.method == "POST" and cliente is None:
        existente = Cliente.objects.filter(empresa=request.empresa_activa, ruc=request.POST.get("ruc", "").strip()).first()
        if existente:
            return JsonResponse({"cliente": datos_cliente(existente), "creado": False})
    form = ClienteForm(request.POST if request.method == "POST" else None, instance=cliente, empresa=request.empresa_activa)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                guardado = form.save()
                auditar(empresa=request.empresa_activa, usuario=request.user, accion="CLIENTE_EDITADO" if cliente else "CLIENTE_CREADO", objeto=guardado)
        except IntegrityError:
            if respuesta_json and cliente is None:
                existente = Cliente.objects.filter(empresa=request.empresa_activa, ruc=form.cleaned_data["ruc"]).first()
                if existente:
                    return JsonResponse({"cliente": datos_cliente(existente), "creado": False})
            form.add_error("ruc", "Ya existe un cliente con este RUC en la empresa.")
        else:
            if modal:
                messages.success(request, "Cliente creado correctamente." if cliente is None else "Cliente actualizado correctamente.")
                return JsonResponse({"success": True, "id": guardado.pk})
            if respuesta_json:
                return JsonResponse({"cliente": datos_cliente(guardado), "creado": cliente is None}, status=201 if cliente is None else 200)
            messages.success(request, "Cliente guardado correctamente.")
            return redirect("masiscam:cliente_detalle", pk=guardado.pk)
    if modal and request.method == "POST":
        contexto = {"form": form, "cliente": cliente, "titulo": "Editar cliente" if cliente else "Crear cliente"}
        return _respuesta_formulario_modal(request, "masiscam/cliente_form.html", contexto, form, status=400)
    if respuesta_json and request.method == "POST":
        return JsonResponse({"errores": form.errors.get_json_data()}, status=400)
    return render(request, "masiscam/cliente_form.html", {"form": form, "cliente": cliente, "titulo": "Editar cliente" if cliente else "Crear cliente"})


@permiso_masiscam_required("clientes_crear")
def cliente_crear(request):
    return _cliente_formulario(request)


@permiso_masiscam_required("clientes_editar")
def cliente_editar(request, pk):
    cliente = get_object_or_404(Cliente, pk=pk, empresa=request.empresa_activa)
    return _cliente_formulario(request, cliente)


def _equipo(request, pk):
    if request.cliente_usuario:
        equipo = get_object_or_404(Equipo.objects.select_related("proyecto", "cliente"), pk=pk)
        _comprobar_equipo_cliente(request, equipo)
        if equipo.estado != Equipo.Estado.ACTIVO:
            raise PermissionDenied("El equipo no está activo.")
        return equipo
    return get_object_or_404(_equipos_autorizados(request), pk=pk)


def _contexto_formulario_producto(request, form, equipo=None):
    producto = Equipo(tipo_producto=form.tipo_producto)
    contexto = {"form": form, "equipo": equipo, "producto_codigo": form.tipo_producto,
                "producto_singular": producto.producto_singular, "titulo_informacion": producto.titulo_informacion,
                "cliente_seleccionado": form.fields["cliente"].queryset.filter(pk=form.cliente_inicial["id"]).first() if form.cliente_inicial else None,
                "titulo": ("Editar " if equipo else "Crear ") + producto.producto_singular.lower(),
                "cliente_form": ClienteForm(empresa=request.empresa_activa, prefix="nuevo")}
    contexto.update(_contexto_permisos(request))
    return contexto


@permiso_masiscam_required("equipos_crear")
def ficha_crear(request):
    tipo = request.GET.get("tipo", "REDUCTOR").upper()
    if tipo not in Equipo.TipoProducto.values:
        raise Http404
    cliente_id = request.GET.get("cliente")
    inicial = {}
    if cliente_id:
        if not cliente_id.isdecimal() or len(cliente_id) > 18:
            raise Http404
        inicial["cliente"] = get_object_or_404(clientes_autorizados(usuario=request.user, empresa=request.empresa_activa), pk=cliente_id).pk
    form = FichaEquipoForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        empresa=request.empresa_activa, usuario=request.user, tipo_producto=tipo, initial=inicial,
    )
    if request.method == "POST" and form.is_valid():
        try:
            equipo = form.save(usuario=request.user)
        except (IntegrityError, ValidationError) as exc:
            form.add_error(None, str(exc))
        else:
            auditar(empresa=request.empresa_activa, usuario=request.user, accion="FICHA_EQUIPO_CREADA", objeto=equipo)
            if equipo.tipo_producto == Equipo.TipoProducto.REDUCTOR and settings.MASISCAM_TECNICA_LOCAL:
                # Vincula de inmediato el catálogo activo de configuración exacta (si hay uno solo); no bloquea el registro.
                from .tecnica_services import planos_compatibles_equipo
                try:
                    planos_compatibles_equipo(usuario=request.user, empresa=request.empresa_activa, equipo=equipo)
                except (PermissionDenied, ValidationError):
                    pass
            if _es_modal(request):
                messages.success(request, "Equipo registrado correctamente.")
                return JsonResponse({"success": True, "id": equipo.pk})
            messages.success(request, "Ficha del equipo creada correctamente.")
            return redirect("masiscam:taller_equipo", pk=equipo.pk)
    contexto = _contexto_formulario_producto(request, form)
    if _es_modal(request) and request.method == "POST":
        return _respuesta_formulario_modal(request, "masiscam/ficha_form.html", contexto, form, status=400)
    return render(request, "masiscam/ficha_form.html", contexto)


@masiscam_access_required
def ficha_detalle(request, pk):
    equipo = _equipo(request, pk)
    placa = equipo.fotografia_placa
    placa_disponible = bool(placa and placa.storage.exists(placa.name))
    if request.GET.get("foto") == "placa":
        if not placa_disponible:
            raise Http404
        try:
            archivo = placa.open("rb")
        except FileNotFoundError:
            raise Http404
        archivo.close()
        return _archivo_protegido(placa)
    return _render_ficha(request, equipo, placa_disponible=placa_disponible)


@require_GET
@masiscam_access_required
def equipo_informe(request, pk):
    equipo = _equipo(request, pk)
    activo = (
        equipo.proyecto.empresa.activa
        and equipo.estado != Equipo.Estado.INACTIVO
        and equipo.proyecto.estado != Proyecto.Estado.ARCHIVADO
    )
    contexto = {"equipo": equipo, "activo": activo, "privado": True}
    if activo:
        contexto.update(_contexto_documentos_drive(equipo, request))
    return render(request, "masiscam/equipo_informe.html", contexto)


def _render_ficha(request, equipo, registro_form=None, placa_disponible=None, status=200):
    if placa_disponible is None:
        placa = equipo.fotografia_placa
        placa_disponible = bool(placa and placa.storage.exists(placa.name))
    contexto = {"equipo": equipo, "placa_disponible": placa_disponible,
                "es_cliente": bool(request.cliente_usuario),
                "registros": equipo.registros.all(),
                "registro_form": registro_form if registro_form is not None else RegistroEquipoForm()}
    contexto.update(_contexto_permisos(request))
    contexto.update(_contexto_documentos_drive(equipo, request))
    from .access import puede_auditar_inactivos
    contexto['auditoria_inactivos']=puede_auditar_inactivos(request)
    if equipo.estado=='INACTIVO':
        for permiso in ('editar','archivar','documentos','reemplazar','qr','visibilidad'):
            contexto['puede_'+permiso]=False
    contexto["privado"] = True
    if request.cliente_usuario and equipo.estado != Equipo.Estado.INACTIVO:
        contexto["documentos_cliente"] = _documentos_cliente(request).filter(equipo=equipo, proyecto=equipo.proyecto)
    return render(request, "masiscam/ficha_detalle.html", contexto, status=status)


@require_POST
@permiso_masiscam_required("editar")
def registro_crear(request, pk):
    equipo = _equipo(request, pk)
    from .access import validar_equipo_operativo
    validar_equipo_operativo(equipo)
    form = RegistroEquipoForm(request.POST, request.FILES)
    if not form.is_valid():
        return _render_ficha(request, equipo, registro_form=form, status=400)
    archivos = form.cleaned_data["archivos"]
    with transaction.atomic():
        Empresa.objects.select_for_update(of=("self",),no_key=True).order_by("pk").first()
        validar_equipo_operativo(equipo,bloquear=True)
        registro, creado = RegistroEquipo.objects.get_or_create(
            equipo=equipo, clave_creacion=form.cleaned_data["clave_creacion"],
            defaults={campo: form.cleaned_data[campo] for campo in ("tipo", "fecha", "observacion")},
        )
        if hasattr(registro, "expediente_mantenimiento"):
            raise PermissionDenied("Gestione las evidencias desde el expediente.")
        if creado:
            renumerar(equipo.pk, registro.tipo)
            auditar(empresa=request.empresa_activa, usuario=request.user, accion="REGISTRO_EQUIPO_CREADO",
                    objeto=registro, proyecto=equipo.proyecto)
        if archivos:
            registrar_archivos(registro, archivos)
    if not archivos:
        messages.success(request, "Registro guardado. Puede adjuntar documentos más adelante.")
    elif subir_archivos(registro, archivos):
        messages.success(request, "Registro guardado. Puede consultar el estado de Drive en el historial.")
    else:
        encolar_revision(registro.pk)
        messages.error(request, "Registro guardado con archivos sin confirmar. Use Reintentar carga para volver a adjuntar los archivos pendientes.")
    return redirect(reverse("masiscam:ficha_detalle", args=[pk]) + "#historial-registros")


@require_http_methods(["GET", "POST"])
@permiso_masiscam_required("editar")
def registro_reintentar(request, pk, registro_pk):
    equipo = _equipo(request, pk)
    registro = get_object_or_404(RegistroEquipo, pk=registro_pk, equipo=equipo)
    if hasattr(registro, "expediente_mantenimiento"):
        raise PermissionDenied("Gestione las evidencias desde el expediente.")
    form = RegistroArchivosForm(request.POST if request.method == "POST" else None,
                                request.FILES if request.method == "POST" else None)
    if request.method == "GET" or not form.is_valid():
        return render(request, "masiscam/registro_archivos.html", {
            "equipo": equipo, "registro": registro, "form": form,
            "pendientes": registro.archivos.exclude(estado=ArchivoRegistro.Estado.DISPONIBLE),
        }, status=400 if request.method == "POST" else 200)
    with transaction.atomic():
        registro = RegistroEquipo.objects.select_for_update(of=("self",),no_key=True).get(pk=registro_pk, equipo=equipo)
        registrar_archivos(registro, form.cleaned_data["archivos"])
    if not registro.drive_folder_id or registro.drive_error:
        encolar_carpeta_registro(registro.pk)
        registro.refresh_from_db()
    subir_archivos(registro, form.cleaned_data["archivos"])
    for archivo in registro.archivos.exclude(estado=ArchivoRegistro.Estado.DISPONIBLE):
        try:
            sincronizar_archivo(archivo.pk)
        except Exception:
            pass
    if registro.drive_error or registro.archivos.exclude(estado=ArchivoRegistro.Estado.DISPONIBLE).exists():
        encolar_revision(registro.pk)
        messages.error(request, "Quedan archivos pendientes o un error de Drive. Vuelva a adjuntar los archivos indicados en Reintentar carga.")
    else:
        messages.success(request, "Registro sincronizado con Drive.")
    return redirect(reverse("masiscam:ficha_detalle", args=[pk]) + "#historial-registros")


@require_http_methods(["GET", "POST"])
@permiso_masiscam_required("archivar")
def registro_editar(request, pk, registro_pk):
    equipo = _equipo(request, pk)
    registro = get_object_or_404(RegistroEquipo, pk=registro_pk, equipo=equipo)
    if hasattr(registro, "expediente_mantenimiento"):
        raise PermissionDenied("Registro vinculado a un expediente inmutable.")
    form = RegistroFechaForm(request.POST if request.method == "POST" else None, instance=registro)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            Empresa.objects.select_for_update(of=("self",),no_key=True).order_by("pk").first()
            registro = RegistroEquipo.objects.select_for_update(of=("self",),no_key=True).get(pk=registro_pk, equipo=equipo)
            anterior = registro.fecha
            registro.fecha = form.cleaned_data["fecha"]
            registro.save(update_fields=["fecha"])
            renumerar(equipo.pk, registro.tipo, forzar=True)
            auditar(empresa=request.empresa_activa, usuario=request.user, accion="REGISTRO_FECHA_EDITADA",
                    objeto=registro, proyecto=equipo.proyecto,
                    detalle={"fecha_anterior": str(anterior), "fecha": str(registro.fecha), "tipo": registro.tipo})
        try:
            sincronizar_grupo(equipo.pk, registro.tipo)
        except Exception:
            encolar_revision(registro.pk)
            messages.error(request, "Fecha guardada. La reorganización de Drive quedó pendiente; conserve el registro y reintente desde Editar registro.")
        else:
            messages.success(request, "Fecha guardada. Numeración y carpetas de Drive reorganizadas.")
        return redirect(reverse("masiscam:ficha_detalle", args=[pk]) + "#historial-registros")
    return render(request, "masiscam/registro_editar.html", {"equipo": equipo, "registro": registro, "form": form},
                  status=400 if request.method == "POST" else 200)


@require_http_methods(["GET", "POST"])
@permiso_masiscam_required("archivar")
def registro_eliminar(request, pk, registro_pk):
    equipo = _equipo(request, pk)
    registro = get_object_or_404(RegistroEquipo, pk=registro_pk, equipo=equipo)
    if hasattr(registro, "expediente_mantenimiento"):
        raise PermissionDenied("No puede eliminar un registro con expediente.")
    if request.method == "GET":
        return render(request, "masiscam/registro_eliminar.html", {"equipo": equipo, "registro": registro})
    if request.POST.get("confirmar") != "eliminar":
        return HttpResponse("Debe confirmar la eliminacion.", status=400)
    try:
        with transaction.atomic():
            # Same lock and order as folder creation: deletion cannot race a retry.
            from accounts.models import Empresa
            Empresa.objects.select_for_update(of=("self",),no_key=True).order_by("pk").first()
            registro = RegistroEquipo.objects.select_for_update(of=("self",),no_key=True).select_related("equipo").get(
                pk=registro_pk, equipo=equipo)
            servicio = GoogleDriveService()
            carpeta = servicio.validar_carpeta_registro_eliminable(registro)
            auditar(empresa=request.empresa_activa, usuario=request.user, accion="REGISTRO_EQUIPO_ELIMINADO",
                    objeto=registro, proyecto=equipo.proyecto,
                    detalle={"equipo_id": equipo.pk, "tipo": registro.tipo, "fecha": str(registro.fecha),
                             "drive_folder_id": registro.drive_folder_id, "destino": "eliminacion_permanente"})
            registro.delete()
            renumerar(equipo.pk, registro.tipo)
            servicio.eliminar_permanentemente(carpeta["id"])
    except ValueError as exc:
        messages.error(request, str(exc))
    except Exception:
        messages.error(request, "No se pudo completar la eliminacion en Drive. Se conservaron los datos del registro; intente nuevamente.")
    else:
        messages.success(request, "Carpeta, contenido y registro eliminados permanentemente.")
        if settings.GOOGLE_DRIVE_ENABLED:
            try:
                sincronizar_grupo(equipo.pk, registro.tipo)
            except Exception:
                messages.error(request, "La numeración se actualizó; quedan carpetas por reorganizar en Drive.")
    return redirect(reverse("masiscam:ficha_detalle", args=[pk]) + "#historial-registros")


@permiso_masiscam_required("editar")
def ficha_editar(request, pk):
    equipo = _equipo(request, pk)
    form = FichaEquipoForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        empresa=request.empresa_activa, usuario=request.user,
        equipo=equipo,
    )
    if request.method == "POST" and form.is_valid():
        try:
            equipo = form.save(usuario=request.user)
        except (IntegrityError, ValidationError) as exc:
            form.add_error(None, str(exc))
        else:
            auditar(empresa=request.empresa_activa, usuario=request.user, accion="FICHA_EQUIPO_EDITADA", objeto=equipo)
            messages.success(request, "Ficha del equipo actualizada.")
            return redirect("masiscam:ficha_detalle", pk=equipo.pk)
    return render(request, "masiscam/ficha_form.html", _contexto_formulario_producto(request, form, equipo))


@require_POST
@permiso_masiscam_required("archivar")
def ficha_archivar(request, pk):
    equipo = _equipo(request, pk)
    equipo.estado = Equipo.Estado.INACTIVO
    equipo.consulta_publica_activa = False
    equipo.save(update_fields=["estado", "consulta_publica_activa", "actualizado_en"])
    auditar(empresa=request.empresa_activa, usuario=request.user, accion="FICHA_EQUIPO_ARCHIVADA", objeto=equipo)
    messages.success(request, "Ficha archivada y consulta pública desactivada.")
    return redirect("masiscam:producto_listado", tipo=equipo.tipo_producto.lower())


@require_POST
@permiso_masiscam_required("qr")
def equipo_token_regenerar(request, pk):
    equipo = _equipo(request, pk)
    equipo.regenerar_token()
    equipo.save(update_fields=["token_publico", "actualizado_en"])
    auditar(empresa=request.empresa_activa, usuario=request.user, accion="QR_EQUIPO_REGENERADO", objeto=equipo)
    messages.success(request, "Código QR regenerado; el enlace anterior quedó invalidado.")
    return redirect("masiscam:ficha_detalle", pk=pk)


def _url_publica_equipo(equipo):
    ruta = reverse("masiscam:equipo_publico", args=[equipo.token_publico])
    return f"{settings.MASISCAM_PUBLIC_BASE_URL.rstrip('/')}{ruta}"


def _qr_data_uri(url):
    import qrcode
    salida = BytesIO()
    qrcode.make(url).save(salida, format="PNG")
    return "data:image/png;base64," + b64encode(salida.getvalue()).decode("ascii")


@require_GET
@permiso_masiscam_required("qr")
def equipo_qr(request, pk):
    import qrcode
    equipo = _equipo(request, pk)
    imagen = qrcode.make(_url_publica_equipo(equipo))
    salida = BytesIO()
    imagen.save(salida, format="PNG")
    respuesta = HttpResponse(salida.getvalue(), content_type="image/png")
    disposicion = "attachment" if request.GET.get("download") == "1" else "inline"
    respuesta["Content-Disposition"] = f'{disposicion}; filename="MASISCAM-{equipo.pk}-QR.png"'
    return respuesta


@require_GET
@permiso_masiscam_required("qr")
def equipo_etiqueta(request, pk):
    equipo = _equipo(request, pk)
    empresa_ruc = None  # El logo propio se sirve desde static; pertenece al producto MASISCAM.
    return render(
        request,
        "masiscam/equipo_etiqueta.html",
        {"equipo": equipo, "empresa_ruc": empresa_ruc, "qr_src": _qr_data_uri(_url_publica_equipo(equipo))},
    )


@require_GET
@masiscam_access_required
def equipo_publico(request, token):
    # Conserva los QR impresos: el token único resuelve al ID real, y el
    # informe privado aplica los mismos permisos que el acceso por ID.
    equipo = get_object_or_404(Equipo, token_publico=token)
    equipo = _equipo(request, equipo.pk)
    if not equipo.cliente_id:
        raise EquipoNoAsignado("Este equipo no tiene un cliente asignado.")
    return equipo_informe(request, equipo.pk)


def _puede_ver_documentos(request, equipo):
    from .access import puede_auditar_inactivos
    auditor=puede_auditar_inactivos(request)
    return (request.user.is_authenticated and (equipo.estado != Equipo.Estado.INACTIVO or auditor)
            and tiene_permiso(request, "ver")
            and equipo.proyecto.empresa_id == request.empresa_activa.pk
            and (not request.cliente_usuario or (
                equipo.cliente_id == request.cliente_usuario.pk
                and equipo.cliente.empresa_id == request.empresa_activa.pk)))


def _documentos_listado(request, equipos):
    equipos = list(equipos)
    for equipo in equipos:
        equipo.documentos_contexto = _contexto_documentos_drive(equipo, request, registros=False)
    return equipos


def _contexto_documentos_drive(equipo, request=None, registros=True):
    es_cliente = bool(request and getattr(request, "cliente_usuario", None))
    permitido = _puede_ver_documentos(request,equipo) if request else equipo.estado != Equipo.Estado.INACTIVO
    contexto = {"documentos_drive": [], "error_documentos": False,
                "puede_ver_documentos": permitido, "es_cliente": es_cliente}
    if registros:
        contexto["registros"] = list(equipo.registros.filter(expediente_mantenimiento__isnull=True).prefetch_related("archivos").order_by("fecha", "pk")) if permitido else []
        if permitido and equipo.estado!='INACTIVO' and not es_cliente and settings.GOOGLE_DRIVE_ENABLED:
            for registro in contexto["registros"]:
                if not registro.drive_folder_id and not hasattr(registro, "expediente_mantenimiento"):
                    encolar_carpeta_registro(registro.pk)
                    registro.refresh_from_db(fields=["drive_folder_id", "drive_error"])
            equipo.refresh_from_db(fields=["drive_folder_id"])
    if permitido and equipo.drive_folder_id:
        try:
            contexto["documentos_drive"] = EquipoDriveDocuments(equipo).list()
        except Exception:
            contexto["error_documentos"] = True
    if registros:
        # Assign each file only to its nearest, uniquely owned record folder.
        folders = [r.drive_folder_id for r in contexto["registros"] if r.drive_folder_id]
        owners = dict(RegistroEquipo.objects.filter(drive_folder_id__in=folders)
                      .values("drive_folder_id").annotate(total=Count("pk"))
                      .values_list("drive_folder_id", "total")) if folders else {}
        por_carpeta = {folder: [] for folder in folders}
        for doc in contexto["documentos_drive"]:
            folder = next((f for f in reversed(doc.get("folders", ())) if f in owners), None)
            if folder and owners[folder] == 1:
                por_carpeta[folder].append(doc)
        numeros = {}
        for registro in contexto["registros"]:
            numeros[registro.tipo] = numeros.get(registro.tipo, 0) + 1
            registro.numero_cronologico = numeros[registro.tipo]
            registro.documentos_drive = por_carpeta.get(registro.drive_folder_id, [])
            registro.archivos_pendientes = [a for a in registro.archivos.all() if a.estado != ArchivoRegistro.Estado.DISPONIBLE]
            registro.error_carga = bool(contexto["error_documentos"] or registro.drive_error or any(a.estado == ArchivoRegistro.Estado.ERROR for a in registro.archivos_pendientes))
            registro.carga_pendiente = not registro.drive_folder_id or bool(registro.archivos_pendientes)
        if es_cliente:
            contexto["registros"] = [r for r in contexto["registros"] if r.documentos_drive
                                      and not r.error_carga and not r.carga_pendiente and not contexto["error_documentos"]]
            contexto["documentos_drive"] = [doc for r in contexto["registros"] for doc in r.documentos_drive]
    return contexto


@require_POST
@permiso_masiscam_required("qr")
def equipo_publico_desactivar(request, pk):
    equipo = _equipo(request, pk)
    equipo.consulta_publica_activa = False
    equipo.save(update_fields=["consulta_publica_activa", "actualizado_en"])
    auditar(empresa=request.empresa_activa, usuario=request.user, accion="CONSULTA_EQUIPO_DESACTIVADA", objeto=equipo)
    messages.success(request, "Consulta publica desactivada; el enlace anterior queda invalidado.")
    return redirect("masiscam:ficha_detalle", pk=pk)


@require_GET
@masiscam_access_required
def equipo_documento_privado(request, pk, archivo_id):
    equipo = _equipo(request, pk)
    if not _puede_ver_documentos(request, equipo):
        raise PermissionDenied
    return _servir_documento_drive(equipo, archivo_id)


def _cabeceras_documentos(response):
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return response


@require_GET
def equipo_documento_drive(request, token, archivo_id):
    equipo = Equipo.objects.select_related("proyecto").filter(
        token_publico=token, consulta_publica_activa=True, proyecto__empresa__activa=True,
    ).exclude(estado=Equipo.Estado.INACTIVO).exclude(proyecto__estado=Proyecto.Estado.ARCHIVADO).first()
    if equipo is None or not equipo.drive_folder_id:
        return _cabeceras_documentos(HttpResponse("Documento no disponible.", status=404))
    return equipo_documento_privado(request, equipo.pk, archivo_id)


def _servir_documento_drive(equipo, archivo_id):
    try:
        archivo, nombre, mime = EquipoDriveDocuments(equipo).download(archivo_id)
    except DocumentUnavailable:
        return _cabeceras_documentos(HttpResponse("Documento no disponible.", status=404))
    except Exception:
        return _cabeceras_documentos(HttpResponse("Documento no disponible temporalmente.", status=503))
    response = FileResponse(archivo, as_attachment=True, filename=nombre, content_type=mime)
    response["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'self'"
    return _cabeceras_documentos(response)


@require_GET
def equipo_foto_publica(request, token, tipo):
    equipo = get_object_or_404(
        Equipo.objects.select_related("proyecto"),
        token_publico=token,
        consulta_publica_activa=True,
        proyecto__empresa__activa=True,
    )
    if equipo.estado == Equipo.Estado.INACTIVO or equipo.proyecto.estado == Proyecto.Estado.ARCHIVADO:
        raise Http404
    campo = equipo.fotografia_general if tipo == "equipo" else equipo.fotografia_placa if tipo == "placa" else None
    if not campo:
        raise Http404
    content_type = mimetypes.guess_type(campo.name)[0] or "application/octet-stream"
    return _archivo_protegido(campo)


@require_GET
def imagen_proyecto_publica(request, token, tipo, objeto_pk):
    proyecto = get_object_or_404(Proyecto, token_publico=token, pagina_publica_activa=True, empresa__activa=True)
    if proyecto.estado == Proyecto.Estado.ARCHIVADO:
        raise Http404
    if tipo == "proyecto" and objeto_pk == 0:
        campo = proyecto.imagen_principal
    elif tipo in {"equipo", "placa"} and proyecto.publicar_equipos:
        equipo = get_object_or_404(proyecto.equipos.exclude(estado=Equipo.Estado.INACTIVO), pk=objeto_pk, visible_publico=True)
        campo = equipo.fotografia_general if tipo == "equipo" else equipo.fotografia_placa
    else:
        raise Http404
    if not campo:
        raise Http404
    return _archivo_protegido(campo)


@permiso_masiscam_required("crear")
def proyecto_crear(request):
    form = ProyectoForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                proyecto = form.save(commit=False)
                proyecto.empresa = request.empresa_activa
                proyecto.creado_por = request.user
                proyecto.full_clean(exclude=["imagen_principal"])
                proyecto.save()
                auditar(empresa=request.empresa_activa, usuario=request.user, accion="PROYECTO_CREADO", objeto=proyecto)
        except IntegrityError:
            form.add_error("codigo", "Ya existe un proyecto con este código en la empresa.")
        else:
            encolar_drive(crear_carpeta_proyecto, proyecto.pk)
            if _es_modal(request):
                messages.success(request, "Proyecto creado correctamente.")
                return JsonResponse({"success": True, "id": proyecto.pk})
            messages.success(request, "Proyecto creado; la estructura de Drive se procesará en segundo plano.")
            return redirect("masiscam:proyecto_detalle", pk=proyecto.pk)
    contexto = {"form": form, "titulo": "Crear proyecto"}
    if _es_modal(request) and request.method == "POST":
        return _respuesta_formulario_modal(request, "masiscam/form.html", contexto, form, status=400)
    return render(request, "masiscam/form.html", contexto)


@masiscam_access_required
def proyecto_detalle(request, pk):
    proyecto = _proyecto(request, pk)
    from .recepcion_guards import documentos_protegidos
    contexto = {"proyecto": proyecto, "documento_form": DocumentoForm(proyecto=proyecto), "equipo_form": EquipoForm(empresa=request.empresa_activa, usuario=request.user)}
    contexto.update(_contexto_permisos(request))
    contexto['documentos_generales']=proyecto.documentos.exclude(pk__in=documentos_protegidos().values('pk')).select_related('equipo')
    return render(request, "masiscam/proyecto_detalle.html", contexto)


@permiso_masiscam_required("editar")
def proyecto_editar(request, pk):
    proyecto = _proyecto(request, pk)
    form = ProyectoForm(request.POST or None, request.FILES or None, instance=proyecto)
    if request.method == "POST" and form.is_valid():
        anterior = {campo: getattr(proyecto, campo) for campo in form.changed_data}
        form.save()
        auditar(empresa=request.empresa_activa, usuario=request.user, accion="PROYECTO_EDITADO", objeto=proyecto, detalle={"campos": form.changed_data, "anterior": {k: str(v) for k, v in anterior.items()}})
        messages.success(request, "Proyecto actualizado.")
        return redirect("masiscam:proyecto_detalle", pk=pk)
    return render(request, "masiscam/form.html", {"form": form, "titulo": "Editar proyecto", "proyecto": proyecto})


@permiso_masiscam_required("visibilidad")
def proyecto_visibilidad(request, pk):
    proyecto = _proyecto(request, pk)
    form = VisibilidadProyectoForm(request.POST or None, instance=proyecto)
    if request.method == "POST" and form.is_valid():
        form.save()
        auditar(empresa=request.empresa_activa, usuario=request.user, accion="VISIBILIDAD_ACTUALIZADA", objeto=proyecto, detalle={"campos": form.changed_data})
        messages.success(request, "Visibilidad pública actualizada.")
        return redirect("masiscam:proyecto_detalle", pk=pk)
    return render(request, "masiscam/form.html", {"form": form, "titulo": "Configurar página pública", "proyecto": proyecto})


@require_POST
@permiso_masiscam_required("archivar")
def proyecto_archivar(request, pk):
    proyecto = _proyecto(request, pk)
    proyecto.estado = Proyecto.Estado.ARCHIVADO
    proyecto.save(update_fields=["estado", "actualizado_en"])
    auditar(empresa=request.empresa_activa, usuario=request.user, accion="PROYECTO_ARCHIVADO", objeto=proyecto)
    messages.success(request, "Proyecto archivado.")
    return redirect("masiscam:proyecto_detalle", pk=pk)


@permiso_masiscam_required("equipos_crear")
def equipo_crear(request, pk):
    # One intake form and one authorized creation service for every product type.
    if request.method == "GET":
        return redirect("masiscam:ficha_crear")
    raise PermissionDenied("Utilice el registro de equipos de Taller.")


@permiso_masiscam_required("equipos")
def equipo_editar(request, pk, equipo_pk):
    proyecto = _proyecto(request, pk)
    equipo = get_object_or_404(proyecto.equipos, pk=equipo_pk)
    form = EquipoForm(request.POST or None, request.FILES or None, instance=equipo, empresa=request.empresa_activa, usuario=request.user)
    if request.method == "POST" and form.is_valid():
        form.save()
        auditar(empresa=request.empresa_activa, usuario=request.user, accion="EQUIPO_EDITADO", objeto=equipo, detalle={"campos": form.changed_data})
        return redirect("masiscam:proyecto_detalle", pk=pk)
    return render(request, "masiscam/form.html", {"form": form, "titulo": "Editar equipo", "proyecto": proyecto, "equipo": equipo})


@permiso_masiscam_required("documentos")
def documento_subir(request, pk):
    proyecto = _proyecto(request, pk)
    if request.method == "GET":
        template = "masiscam/_documento_form.html" if _es_modal(request) else "masiscam/form.html"
        return render(request, template, {"form": DocumentoForm(proyecto=proyecto), "proyecto": proyecto, "titulo": "Subir documento"})
    form = DocumentoForm(request.POST, request.FILES, proyecto=proyecto)
    if form.is_valid():
        archivo = form.cleaned_data["archivo"]
        documento = form.save(commit=False)
        documento.proyecto = proyecto
        documento.subido_por = request.user
        documento.nombre_original = archivo.name
        documento.tipo_mime = archivo.content_type
        documento.tamano = archivo.size
        documento.hash_sha256 = archivo.hash_sha256
        try:
            documento.save()
        except IntegrityError:
            messages.error(request, "Este archivo ya fue cargado en el proyecto.")
        else:
            auditar(empresa=request.empresa_activa, usuario=request.user, accion="DOCUMENTO_SUBIDO", objeto=documento)
            encolar_drive(sincronizar_documento, documento.pk)
            if _es_modal(request):
                messages.success(request, "Documento registrado correctamente.")
                return JsonResponse({"success": True, "id": documento.pk})
            messages.success(request, "Documento registrado y enviado a sincronización.")
    else:
        if _es_modal(request):
            return _respuesta_formulario_modal(request, "masiscam/_documento_form.html", {"form": form, "proyecto": proyecto}, form, status=400)
        messages.error(request, "No se pudo cargar: " + "; ".join(sum(form.errors.values(), [])))
    return redirect("masiscam:proyecto_detalle", pk=pk)


@require_POST
@permiso_masiscam_required("reemplazar")
def documento_archivar(request, pk, documento_pk):
    proyecto = _proyecto(request, pk)
    documento = get_object_or_404(proyecto.documentos, pk=documento_pk)
    documento.estado_sincronizacion = Documento.Sincronizacion.ARCHIVADO
    documento.publico = False
    documento.save(update_fields=["estado_sincronizacion", "publico"])
    auditar(empresa=request.empresa_activa, usuario=request.user, accion="DOCUMENTO_ARCHIVADO", objeto=documento)
    messages.success(request, "Documento archivado. El archivo remoto no se eliminó definitivamente.")
    return redirect("masiscam:proyecto_detalle", pk=pk)


@require_POST
@permiso_masiscam_required("documentos")
def documento_reintentar(request, pk, documento_pk):
    proyecto = _proyecto(request, pk)
    documento = get_object_or_404(proyecto.documentos, pk=documento_pk, estado_sincronizacion=Documento.Sincronizacion.ERROR)
    documento.estado_sincronizacion = Documento.Sincronizacion.PENDIENTE
    documento.error_sincronizacion = ""
    documento.save(update_fields=["estado_sincronizacion", "error_sincronizacion"])
    encolar_drive(sincronizar_documento, documento.pk)
    return redirect("masiscam:proyecto_detalle", pk=pk)


@require_POST
@permiso_masiscam_required("qr")
def token_regenerar(request, pk):
    proyecto = _proyecto(request, pk)
    proyecto.regenerar_token()
    proyecto.save(update_fields=["token_publico", "actualizado_en"])
    auditar(empresa=request.empresa_activa, usuario=request.user, accion="TOKEN_REGENERADO", objeto=proyecto)
    messages.success(request, "Token regenerado; el enlace anterior quedó invalidado.")
    return redirect("masiscam:proyecto_detalle", pk=pk)


@require_GET
@permiso_masiscam_required("qr")
def qr_descargar(request, pk):
    import qrcode
    proyecto = _proyecto(request, pk)
    ruta_publica = reverse("masiscam:publico", args=[proyecto.token_publico])
    url = f"{settings.MASISCAM_PUBLIC_BASE_URL.rstrip('/')}{ruta_publica}"
    imagen = qrcode.make(url)
    salida = BytesIO()
    imagen.save(salida, format="PNG")
    respuesta = HttpResponse(salida.getvalue(), content_type="image/png")
    disposicion = "attachment" if request.GET.get("download") == "1" else "inline"
    respuesta["Content-Disposition"] = f'{disposicion}; filename="MASISCAM-{proyecto.pk}-QR.png"'
    auditar(empresa=request.empresa_activa, usuario=request.user, accion="QR_DESCARGADO", objeto=proyecto)
    return respuesta


@require_GET
@permiso_masiscam_required("qr")
def etiqueta_qr(request, pk):
    proyecto = _proyecto(request, pk)
    ruta = reverse("masiscam:publico", args=[proyecto.token_publico])
    url = f"{settings.MASISCAM_PUBLIC_BASE_URL.rstrip('/')}{ruta}"
    return render(request, "masiscam/etiqueta_qr.html", {"proyecto": proyecto, "qr_src": _qr_data_uri(url)})


@masiscam_access_required
def historial(request, pk):
    if not tiene_permiso(request, "historial"):
        raise PermissionDenied("No tiene permiso para ver el historial.")
    proyecto = _proyecto(request, pk)
    pagina=paginar_listado(request,proyecto.historial.select_related('usuario').order_by('-creado_en'),{'accion':'Acción','usuario__username':'Usuario','objeto_tipo':'Objeto'})
    return render(request, "masiscam/historial.html", {"proyecto": proyecto, "eventos":pagina,'pagina':pagina})


@require_GET
def publico(request, token):
    proyecto = get_object_or_404(Proyecto.objects.prefetch_related("equipos", "documentos"), token_publico=token)
    activo = proyecto.empresa.activa and proyecto.pagina_publica_activa and proyecto.estado != Proyecto.Estado.ARCHIVADO
    documentos = proyecto.documentos.filter(publico=True, estado_sincronizacion=Documento.Sincronizacion.SINCRONIZADO) if activo else Documento.objects.none()
    equipos = proyecto.equipos.filter(visible_publico=True).exclude(estado=Equipo.Estado.INACTIVO) if activo and proyecto.publicar_equipos else proyecto.equipos.none()
    if not proyecto.publicar_descripcion:
        proyecto.descripcion = ""
    return render(request, "masiscam/publico.html", {"proyecto": proyecto, "activo": activo, "documentos": documentos, "equipos": equipos})


@require_GET
def documento_publico(request, token, documento_pk):
    documento = get_object_or_404(Documento.objects.select_related("proyecto"), pk=documento_pk, proyecto__token_publico=token, proyecto__pagina_publica_activa=True, proyecto__empresa__activa=True, publico=True, estado_sincronizacion=Documento.Sincronizacion.SINCRONIZADO)
    if documento.proyecto.estado == Proyecto.Estado.ARCHIVADO:
        raise Http404
    return _archivo_protegido(documento.archivo, filename=documento.nombre_original, attachment=True)


def _archivo_protegido(campo, *, filename=None, attachment=False):
    from pathlib import Path
    if not campo:
        raise Http404
    try:
        root = Path(settings.MEDIA_ROOT).resolve()
        candidate = Path(campo.path).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise Http404
        response = FileResponse(campo.open("rb"), as_attachment=attachment,
                                filename=filename or candidate.name,
                                content_type=mimetypes.guess_type(candidate.name)[0] or "application/octet-stream")
    except (OSError, ValueError, SuspiciousFileOperation):
        raise Http404 from None
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_GET
@masiscam_access_required
def proyecto_imagen_privada(request, pk):
    return _archivo_protegido(_proyecto(request, pk).imagen_principal)


@require_GET
@masiscam_access_required
def equipo_foto_privada(request, pk, tipo):
    equipo = _equipo(request, pk)
    if tipo not in {"equipo", "placa"}:
        raise Http404
    return _archivo_protegido(equipo.fotografia_general if tipo == "equipo" else equipo.fotografia_placa)


@require_GET
@masiscam_access_required
def documento_privado(request, pk, documento_pk):
    from .recepcion_guards import documento_protegido
    if documento_protegido(documento_pk):
        raise PermissionDenied("Consulte el documento desde su expediente.")
    proyecto = _proyecto(request, pk)
    documentos = proyecto.documentos.exclude(estado_sincronizacion=Documento.Sincronizacion.ARCHIVADO)
    from .access import puede_auditar_inactivos
    if not puede_auditar_inactivos(request):
        documentos=documentos.exclude(equipo__estado=Equipo.Estado.INACTIVO)
    if request.cliente_usuario:
        documentos = documentos.filter(equipo__in=_equipos_autorizados(request))
    documento = get_object_or_404(documentos, pk=documento_pk)
    return _archivo_protegido(documento.archivo, filename=documento.nombre_original, attachment=True)


@require_GET
@masiscam_access_required
def proyectos(request):
    pagina=paginar_listado(request,Proyecto.objects.filter(empresa=request.empresa_activa).exclude(codigo='BIBLIOTECA-TECNICA').order_by('-actualizado_en'))
    contexto = {'proyectos':pagina,'pagina':pagina}
    contexto.update(_contexto_permisos(request))
    return render(request, "masiscam/proyectos.html", contexto)
