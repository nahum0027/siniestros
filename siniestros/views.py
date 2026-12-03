"""
Vistas de la app de siniestros.

Campo (celular):
  /                               formulario de captura (requiere permiso capturar)
  /api/enviar/                    recibe un siniestro nuevo
Oficina:
  /reportes/                      lista (agente: solo los suyos; revisor: todos)
  /reportes/<folio>/              detalle + historial
  /reportes/<folio>/editar/       mismo formulario, con los datos cargados (revisor)
  /api/reportes/<folio>/          guarda la edición
  /reportes/<folio>/estado/       validar / reabrir
  /descargar/<folio>/<archivo>    descarga un formato
"""
import json
import re
import uuid
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from pathlib import Path

from . import servicios as sv, tablero
from .models import Cambio, Siniestro

STATIC = Path(__file__).resolve().parent / "static" / "siniestros"


def _json_401(view):
    """Para la API: si la sesión expiró regresa 401 en JSON (no redirige al login),
    así la cola del celular sabe que debe pedir que inicien sesión."""
    def envuelta(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"ok": False, "error": "sesion", "mensaje": "Tu sesión expiró"}, status=401)
        return view(request, *args, **kwargs)
    return envuelta


def _cfg_usuario(user):
    return {
        "usuario": user.username,
        "nombre": user.get_full_name() or user.username,
        "puede_revisar": sv.puede_revisar(user),
        "ir_inicio": sv.puede_revisar(user) or sv.puede_llenar_liberacion(user),
    }


# ------------------------------------------------------------------ inicio
@login_required
def inicio(request):
    """Pantalla de inicio con los módulos. Los agentes de campo (un solo módulo) van directo a capturar."""
    u = request.user
    puede_capturar, revisor, lib = u.has_perm("siniestros.capturar_siniestro"), sv.ve_todo(u), sv.puede_liberar(u)
    llenar_lib = sv.puede_llenar_liberacion(u)
    # rol Consulta: ve el tablero de inicio y el apartado de reportes (sin capturar ni revisar)
    consulta = u.has_perm("siniestros.consultar_siniestro") and not sv.puede_revisar(u)
    if puede_capturar and not revisor and not llenar_lib:
        return redirect("formulario")
    if not sv.puede_revisar(u) and not llenar_lib and not consulta:
        return redirect("lista")
    if revisor:
        base = Siniestro.objects.all()
    elif lib:  # rol Liberación exprés: todas las liberaciones (y lo que haya capturado)
        base = Siniestro.objects.filter(Q(tipo=Siniestro.Tipo.LIBERACION) | Q(capturado_por=u))
        revisor = True
    else:
        base = Siniestro.objects.filter(capturado_por=u)
    pendientes = [Siniestro.Estado.ENVIADO, Siniestro.Estado.REVISION]
    hoy = timezone.localdate()
    S, L = Siniestro.Tipo.SINIESTRO, Siniestro.Tipo.LIBERACION
    return render(request, "siniestros/inicio.html", {
        "puede_capturar": puede_capturar, "revisor": revisor, "puede_liberar": lib, "llenar_lib": llenar_lib,
        "puede_validar": sv.puede_revisar(u), "consulta": consulta,
        "sin_pend": base.filter(tipo=S, estado__in=pendientes).count(),
        "sin_hoy": base.filter(tipo=S, creado__date=hoy).count(),
        "lib_pend": base.filter(tipo=L, estado__in=pendientes).count(),
        "lib_hoy": base.filter(tipo=L, creado__date=hoy).count(),
        "total": base.count(), "pendientes": base.filter(estado__in=pendientes).count(),
        "recientes": base.select_related("capturado_por")[:5],
        # tablero con números y gráficas: revisores, administradores y rol Consulta
        "t": tablero.calcular(base, request.GET.get("periodo", "mes"),
                              desde=request.GET.get("desde"), hasta=request.GET.get("hasta"))
             if sv.puede_revisar(u) or consulta else None,
    })


# ------------------------------------------------------------------ captura en campo
@login_required
def formulario(request):
    if not request.user.has_perm("siniestros.capturar_siniestro"):
        # "/" es la página de captura; quien no captura (Consulta, Liberación exprés) va a su inicio
        return redirect("inicio")
    cfg = {"modo": "captura", "usuario": _cfg_usuario(request.user), "url_guardar": "/api/enviar/"}
    return render(request, "siniestros/formulario.html", {"cfg": cfg})


@require_POST
@_json_401
def enviar(request):
    if not request.user.has_perm("siniestros.capturar_siniestro"):
        return JsonResponse({"ok": False, "error": "permiso"}, status=403)
    try:
        j = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "JSON inválido"}, status=400)

    id_cliente = str(j.get("id_cliente") or uuid.uuid4())[:64]
    previo = Siniestro.objects.filter(id_cliente=id_cliente).first()
    if previo:  # el celular reintentó un envío que sí había llegado
        return JsonResponse(_respuesta(request, previo))

    ahora = datetime.now()
    sufijo = re.sub(r"[^A-Za-z0-9]", "", id_cliente)[-4:].upper() or "0000"
    try:
        with transaction.atomic():
            s = Siniestro(folio=f"SIN-{ahora:%Y%m%d-%H%M%S}-{sufijo}", id_cliente=id_cliente,
                          datos=sv.limpiar(j), capturado_por=request.user)
            s.copiar_resumen()
            s.save()
            sv.guardar_imagenes(s, j)
            s.datos["fotos"], _ = sv.guardar_fotos(s, j)
            s.save(update_fields=["datos"])
            sv.regenerar_documentos(s)
            Cambio.objects.create(siniestro=s, usuario=request.user, tipo=Cambio.Tipo.CREADO,
                                  descripcion="Capturado en campo")
    except Exception as e:
        return JsonResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status=500)

    sv.enviar_correo(s, request)
    return JsonResponse(_respuesta(request, s))


def _respuesta(request, s):
    return {
        "ok": True,
        "folio": s.folio,
        "url_reporte": f"/reportes/{s.folio}/",
        "archivos": [{"nombre": a, "url": f"/descargar/{s.folio}/{a}"} for a in s.documentos()]
                    if sv.puede_descargar_originales(request.user, s) else [],
    }


# ------------------------------------------------------------------ consulta
@login_required
def lista(request):
    qs = Siniestro.objects.select_related("capturado_por")
    revisor = sv.ve_todo(request.user)  # en la lista, "revisor" = ve todos los reportes
    solo_lib = sv.solo_liberaciones(request.user)
    filtro_base = Q()
    if solo_lib:
        filtro_base = Q(tipo=Siniestro.Tipo.LIBERACION) | Q(capturado_por=request.user)
        revisor = True
    elif not revisor:
        filtro_base = Q(capturado_por=request.user)
    qs = qs.filter(filtro_base)
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(folio__icontains=q) | Q(ruta__icontains=q) | Q(economico__icontains=q)
                       | Q(ejecutivo__icontains=q) | Q(lugar__icontains=q))
    tipo = request.GET.get("tipo", "")
    if tipo in Siniestro.Tipo.values:
        qs = qs.filter(tipo=tipo)
    estado = request.GET.get("estado", "")
    if estado in Siniestro.Estado.values:
        qs = qs.filter(estado=estado)
    desde, hasta = request.GET.get("desde", ""), request.GET.get("hasta", "")
    if desde:
        qs = qs.filter(fecha_hecho__gte=desde)
    if hasta:
        qs = qs.filter(fecha_hecho__lte=hasta)

    pagina = Paginator(qs, 25).get_page(request.GET.get("p"))
    base = Siniestro.objects.filter(filtro_base)
    cortos = {"ENVIADO": "Por revisar", "REVISION": "En revisión", "VALIDADO": "Validados"}
    estados = [(e, cortos[e], base.filter(estado=e).count()) for e in Siniestro.Estado.values]
    return render(request, "siniestros/lista.html", {
        "pagina": pagina, "q": q, "estado": estado, "desde": desde, "hasta": hasta,
        "estados": estados, "total": base.count(), "revisor": revisor, "tipo": tipo,
        "tipos": [(t, n, base.filter(tipo=t).count()) for t, n in (("SINIESTRO", "Siniestros"), ("LIBERACION", "Liberaciones exprés"))],
        "puede_capturar": request.user.has_perm("siniestros.capturar_siniestro"),
        "puede_liberar": sv.puede_llenar_liberacion(request.user),
        "puede_revisar": sv.puede_revisar(request.user), "solo_lib": solo_lib,
    })


@login_required
def descargas(request):
    """Historial general: quién descargó qué formato y cuándo (revisores y administradores)."""
    if not sv.puede_revisar(request.user):
        raise PermissionDenied
    qs = Cambio.objects.filter(tipo=Cambio.Tipo.DESCARGA).select_related("usuario", "siniestro")
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(siniestro__folio__icontains=q) | Q(usuario__username__icontains=q)
                       | Q(usuario__first_name__icontains=q) | Q(usuario__last_name__icontains=q))
    desde, hasta = request.GET.get("desde", ""), request.GET.get("hasta", "")
    if desde:
        qs = qs.filter(fecha__date__gte=desde)
    if hasta:
        qs = qs.filter(fecha__date__lte=hasta)
    return render(request, "siniestros/descargas.html", {
        "pagina": Paginator(qs, 50).get_page(request.GET.get("p")), "q": q, "desde": desde, "hasta": hasta,
        "total": qs.count(),
    })


@login_required
def detalle(request, folio):
    s = get_object_or_404(Siniestro.objects.select_related("capturado_por", "validado_por"), folio=folio)
    if not sv.puede_ver(request.user, s):
        raise Http404
    imagenes = [(n, sv.etiqueta(n)) for n in sv.IMAGENES if sv.ruta_imagen(s, n)]
    return render(request, "siniestros/detalle.html", {
        "s": s, "d": s.datos, "imagenes": imagenes, "fotos": sv.fotos_para_mostrar(s),
        "danos": [n.capitalize() for n in sv.lista_danos(s.datos)],
        "mapa": sv.link_mapa(s.datos),
        "resumen": sv.resumen_secciones(s),
        # el rol Consulta solo ve el reporte como quedó, sin el historial de correcciones
        "cambios": s.cambios.exclude(tipo=Cambio.Tipo.DESCARGA).select_related("usuario")
                   if sv.ve_historial(request.user) else None,
        "descargas": s.cambios.filter(tipo=Cambio.Tipo.DESCARGA).select_related("usuario")[:50]
                     if sv.puede_revisar(request.user) else None,
        "revisor": sv.ve_todo(request.user),
        "puede_descargar": sv.puede_descargar(request.user, s),
        "puede_originales": sv.puede_descargar_originales(request.user, s),
        "puede_editar": sv.puede_editar(request.user, s),
        "puede_validar": sv.puede_validar(request.user, s),
        "puede_reabrir": request.user.has_perm("siniestros.reabrir_siniestro") and s.bloqueado,
        "puede_borrar": request.user.has_perm("siniestros.borrar_siniestro"),
        "guardado": request.GET.get("guardado"), "sin_cambios": request.GET.get("sin_cambios"),
    })


@login_required
def imagen(request, folio, nombre):
    s = get_object_or_404(Siniestro, folio=folio)
    if not sv.puede_ver(request.user, s) or nombre not in sv.IMAGENES:
        raise Http404
    p = sv.ruta_imagen(s, nombre)
    if not p:
        raise Http404
    return FileResponse(open(p, "rb"))


@login_required
def foto(request, folio, nombre):
    s = get_object_or_404(Siniestro, folio=folio)
    p = sv.ruta_foto(s, nombre) if sv.puede_ver(request.user, s) else None
    if not p:
        raise Http404
    return FileResponse(open(p, "rb"))


@login_required
def descargar(request, folio, archivo):
    s = get_object_or_404(Siniestro, folio=folio)
    if not sv.puede_descargar(request.user, s):
        raise Http404
    if not archivo.endswith(".pdf") and not sv.puede_descargar_originales(request.user, s):
        raise Http404  # el rol Consulta solo descarga PDF
    if archivo.endswith(".pdf"):  # PDF de un formato: se convierte al pedirlo (y se guarda)
        base = archivo[:-4]
        original = next((d for d in s.documentos() if d.rsplit(".", 1)[0] == base), None)
        if not original:
            raise Http404
        p = sv.pdf_de(s, original)
        if not p:
            messages.error(request, "No se pudo generar el PDF en este momento. Descarga el formato original e inténtalo más tarde.")
            return redirect("detalle", folio=folio)
        sv.registrar_descarga(s, request.user, archivo)
        return FileResponse(open(p, "rb"), as_attachment=True, filename=f"{folio}_{archivo}")
    if archivo not in s.documentos():
        raise Http404
    sv.registrar_descarga(s, request.user, archivo)
    return FileResponse(open(s.carpeta / archivo, "rb"), as_attachment=True, filename=f"{folio}_{archivo}")


# ------------------------------------------------------------------ edición (revisor)
@login_required
def editar(request, folio):
    s = get_object_or_404(Siniestro, folio=folio)
    if s.es_liberacion:
        return redirect("liberacion_editar", folio=folio)
    if not sv.puede_editar(request.user, s):
        messages.error(request, "Este reporte está validado y ya no se puede editar." if s.bloqueado
                       else "No tienes permiso para editar reportes.")
        return redirect("detalle", folio=folio)
    datos = dict(s.datos)
    for n in sv.IMAGENES:
        url = sv.imagen_como_data_url(s, n)
        if url:
            datos[n] = url
    datos["fotos"] = {c: [f"srv:{n}" for n in lista] for c, lista in (s.datos.get("fotos") or {}).items()}
    cfg = {"modo": "editar", "folio": s.folio, "version": s.actualizado.isoformat(),
           "usuario": _cfg_usuario(request.user), "datos": datos,
           "url_guardar": f"/api/reportes/{s.folio}/", "url_volver": f"/reportes/{s.folio}/"}
    return render(request, "siniestros/formulario.html", {"cfg": cfg})


@require_POST
@_json_401
def guardar_edicion(request, folio):
    s = get_object_or_404(Siniestro, folio=folio)
    if not sv.puede_editar(request.user, s):
        return JsonResponse({"ok": False, "error": "Este reporte está validado o no tienes permiso."}, status=403)
    try:
        j = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "JSON inválido"}, status=400)

    nuevos = sv.limpiar(j)
    cambios = sv.diferencias(s.datos, nuevos)
    with transaction.atomic():
        imgs = sv.guardar_imagenes(s, j)
        cambios += [{"campo": n, "etiqueta": sv.etiqueta(n), "antes": "(imagen)", "despues": "(imagen nueva)"} for n in imgs]
        fotos, cambios_fotos = sv.guardar_fotos(s, j)
        cambios += cambios_fotos
        nuevos["fotos"] = fotos
        if not cambios:
            return JsonResponse({"ok": True, "sin_cambios": True, "url_reporte": f"/reportes/{s.folio}/"})
        s.datos = nuevos
        s.copiar_resumen()
        if s.estado == Siniestro.Estado.ENVIADO:
            s.estado = Siniestro.Estado.REVISION
        s.save()
        sv.regenerar_documentos(s)
        Cambio.objects.create(siniestro=s, usuario=request.user, tipo=Cambio.Tipo.EDITADO,
                              descripcion=f"{len(cambios)} campo(s) corregido(s)", detalle=cambios)
    return JsonResponse({"ok": True, "cambios": len(cambios), "url_reporte": f"/reportes/{s.folio}/"})


@login_required
@require_POST
def borrar(request, folio):
    """Borra un reporte por completo (datos, historial y archivos). Solo con permiso explícito."""
    s = get_object_or_404(Siniestro.objects.select_related("capturado_por"), folio=folio)
    if not request.user.has_perm("siniestros.borrar_siniestro"):
        raise PermissionDenied
    sv.borrar_reporte(s, request.user, "")
    messages.success(request, f"Se borró el reporte {folio}.")
    return redirect("lista")


@login_required
@require_POST
def cambiar_estado(request, folio):
    s = get_object_or_404(Siniestro, folio=folio)
    accion = request.POST.get("accion")
    if accion == "validar" and sv.puede_validar(request.user, s):
        s.estado, s.validado_por, s.validado_en = Siniestro.Estado.VALIDADO, request.user, timezone.now()
        s.save()
        Cambio.objects.create(siniestro=s, usuario=request.user, tipo=Cambio.Tipo.ESTADO, descripcion="Validado (bloqueado)")
        messages.success(request, "Reporte validado. Ya no se puede editar.")
    elif accion == "revision" and sv.puede_validar(request.user, s) and s.estado == Siniestro.Estado.ENVIADO:
        s.estado = Siniestro.Estado.REVISION
        s.save()
        Cambio.objects.create(siniestro=s, usuario=request.user, tipo=Cambio.Tipo.ESTADO, descripcion="Tomado en revisión")
    elif accion == "reabrir" and s.bloqueado and request.user.has_perm("siniestros.reabrir_siniestro"):
        motivo = request.POST.get("motivo", "").strip()[:200]
        s.estado, s.validado_por, s.validado_en = Siniestro.Estado.REVISION, None, None
        s.save()
        Cambio.objects.create(siniestro=s, usuario=request.user, tipo=Cambio.Tipo.ESTADO,
                              descripcion=f"Reabierto{': ' + motivo if motivo else ''}")
        messages.success(request, "Reporte reabierto; ya se puede corregir.")
    else:
        messages.error(request, "No tienes permiso para esa acción.")
    return redirect("detalle", folio=folio)


# ------------------------------------------------------------------ PWA
def service_worker(request):
    resp = HttpResponse((STATIC / "sw.js").read_text(encoding="utf-8"), content_type="application/javascript")
    resp["Cache-Control"] = "no-cache"
    return resp


def manifest(request):
    return HttpResponse((STATIC / "manifest.json").read_text(encoding="utf-8"),
                        content_type="application/manifest+json")


# ------------------------------------------------------------------ cuenta
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.utils.http import url_has_allowed_host_and_scheme

from .senales import perfil_de


@login_required
def cambiar_contrasena(request):
    perfil = perfil_de(request.user)
    destino = request.GET.get("next") or request.POST.get("next") or ""
    if not url_has_allowed_host_and_scheme(destino, allowed_hosts={request.get_host()}) or destino.startswith("/cuenta/"):
        destino = "/inicio/"
    form = PasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data["new_password1"] == form.cleaned_data["old_password"]:
            form.add_error("new_password1", "La contraseña nueva debe ser distinta a la actual.")
        else:
            user = form.save()
            update_session_auth_hash(request, user)  # no lo saca de la sesión
            perfil.debe_cambiar_contrasena = False
            perfil.contrasena_cambiada_en = timezone.now()
            perfil.save()
            messages.success(request, "Contraseña actualizada.")
            return redirect(destino)
    return render(request, "siniestros/cambiar_contrasena.html", {
        "form": form, "forzado": perfil.debe_cambiar_contrasena, "next": destino,
    })


# ------------------------------------------------------------------ liberación exprés (oficina)
from django.core.exceptions import PermissionDenied
from datetime import date as _date

CAMPOS_LIB = ["fecha", "ejecutivo", "no_empleado", "economico", "ruta",
              "activa_seguro", "motivo_activacion", "causal", "causal_otro", "pase_medico",
              # generalidades (igual que en el reporte de campo, sin anexos)
              "enviar_a", "colision", "responsable", "activa_poliza", "medio_prueba", "nota",
              "alcohol_autoridad", "alcohol_conductor", "alcohol_grados", "b",
              "notas_internas"]  # solo plataforma: no va en el Word/PDF
CASILLAS_LIB = ["danos", "danos_cristal", "danos_carroceria", "danos_retrovisor", "danos_rack", "alcohol", "hay_participe"]
OBLIGATORIOS_LIB = {"fecha": "Fecha", "ejecutivo": "Ejecutivo(a)"}


@login_required
def liberacion(request, folio=None):
    """Alta (sin folio) y edición (con folio) de una liberación exprés."""
    # llenar una nueva: también los agentes de campo; corregir: solo quien tiene capturar_liberacion o revisa
    if not (sv.puede_liberar(request.user) if folio else sv.puede_llenar_liberacion(request.user)):
        raise PermissionDenied
    s = None
    if folio:
        s = get_object_or_404(Siniestro, folio=folio, tipo=Siniestro.Tipo.LIBERACION)
        if not sv.puede_editar(request.user, s):
            messages.error(request, "Este reporte está validado y ya no se puede editar.")
            return redirect("detalle", folio=folio)

    errores = []
    if request.method == "POST":
        datos = {k: request.POST.get(k, "").strip() for k in CAMPOS_LIB}
        datos.update({k: k in request.POST for k in CASILLAS_LIB})
        # el otro partícipe es opcional: si no hubo, no se guardan sus datos de seguro
        datos["b"] = {k: request.POST.get(f"b.{k}", "").strip() if datos["hay_participe"] else ""
                      for k in ("seguro", "garantiza")}
        if s:  # conserva datos viejos que ya no están en la pantalla (p. ej. teléfono y placa)
            datos = {**{k: v for k, v in s.datos.items() if k not in CAMPOS_LIB + CASILLAS_LIB}, **datos}
        try:  # lista de fotos: dataURL (nueva) o {"ref": nombre} (ya guardada)
            fotos_lib = {"fotos": {"otras": json.loads(request.POST.get("fotos_json") or "[]")}}
        except ValueError:
            fotos_lib = {"fotos": {}}
        errores = [n for k, n in OBLIGATORIOS_LIB.items() if not datos[k]]
        if not errores:
            with transaction.atomic():
                if s is None:
                    ahora = datetime.now()
                    id_cliente = uuid.uuid4().hex
                    s = Siniestro(tipo=Siniestro.Tipo.LIBERACION, folio=f"LIB-{ahora:%Y%m%d-%H%M%S}-{id_cliente[-4:].upper()}",
                                  id_cliente=id_cliente, datos=datos, capturado_por=request.user)
                    s.copiar_resumen()
                    s.save()
                    s.datos["fotos"], _ = sv.guardar_fotos(s, fotos_lib)
                    s.save(update_fields=["datos"])
                    sv.regenerar_documentos(s)
                    Cambio.objects.create(siniestro=s, usuario=request.user, tipo=Cambio.Tipo.CREADO,
                                          descripcion="Capturado en oficina (liberación exprés)")
                    nuevo = True
                else:
                    cambios = sv.diferencias(s.datos, datos)
                    datos["fotos"], cambios_fotos = sv.guardar_fotos(s, fotos_lib)
                    cambios += [{**c, "etiqueta": "Fotos del hecho"} for c in cambios_fotos]
                    if not cambios:
                        return redirect(f"/reportes/{s.folio}/?sin_cambios=1")
                    s.datos = datos
                    s.copiar_resumen()
                    if s.estado == Siniestro.Estado.ENVIADO:
                        s.estado = Siniestro.Estado.REVISION
                    s.save()
                    sv.regenerar_documentos(s)
                    Cambio.objects.create(siniestro=s, usuario=request.user, tipo=Cambio.Tipo.EDITADO,
                                          descripcion=f"{len(cambios)} campo(s) corregido(s)", detalle=cambios)
                    nuevo = False
            if nuevo:
                sv.enviar_correo(s, request)
                messages.success(request, f"Liberación exprés {s.folio} guardada.")
                return redirect("detalle", folio=s.folio)
            return redirect(f"/reportes/{s.folio}/?guardado={len(cambios)}")
    else:
        datos = dict(s.datos) if s else {"fecha": _date.today().isoformat()}

    colision = datos.get("colision") or ""
    fotos_previas = ((s.datos.get("fotos") or {}).get("otras") or []) if s else []
    return render(request, "siniestros/liberacion.html", {
        "s": s, "d": datos, "errores": errores, "colisiones": sv.COLISIONES, "destinos": sv.DESTINOS_LIB,
        "fotos_previas": fotos_previas, "max_fotos": sv.FOTOS["otras"][1],
        # un valor viejo que no está en la lista se conserva como opción extra
        "colision_extra": colision if colision and colision not in dict(sv.COLISIONES) else "",
        "causales": sv.CAUSALES, "motivos": sv.MOTIVOS_ACTIVACION,
        "causal_extra": datos.get("causal") if datos.get("causal") and datos.get("causal") not in dict(sv.CAUSALES) else "",
        "motivo_extra": datos.get("motivo_activacion") if datos.get("motivo_activacion")
                        and datos.get("motivo_activacion") not in dict(sv.MOTIVOS_ACTIVACION) else "",
    })
