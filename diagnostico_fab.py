"""Diagnóstico público de respuestas ya recibidas. Nunca solicita ni conserva el documento."""
from datetime import datetime, timezone
import json
import os
import re
from urllib.parse import urlsplit


SENALES = {
    "verificacion_indicada": "La respuesta indica una verificación mediante CF-Mitigated.",
    "verificacion_html": "El lector encontró una página de verificación o denegación.",
    "limite_solicitudes": "El servidor indica un límite de solicitudes.",
    "autenticacion": "El servidor solicita autenticación.",
    "no_disponible": "El servicio indicó indisponibilidad temporal.",
    "acceso_denegado": "El acceso fue denegado. El estado 403 por sí solo no identifica el motivo.",
}


def diagnosticar(respuesta, cabeceras, *, verificacion_html=False):
    """Sólo códigos y referencias de formato conocido, incluso con cabeceras no fiables."""
    estado = respuesta.status
    if cabeceras.get("cf-mitigated", "").strip().lower() == "challenge":
        senal = "verificacion_indicada"
    elif verificacion_html:
        senal = "verificacion_html"
    else:
        senal = {401: "autenticacion", 403: "acceso_denegado",
                 429: "limite_solicitudes", 503: "no_disponible"}[estado]

    peticion = getattr(respuesta, "request", None)
    metodo = peticion.method if peticion is not None else "GET"  # urllib sólo lee la ficha.
    url = getattr(respuesta, "url", None)
    ruta = urlsplit(url).path if isinstance(url, str) else ""
    datos = {
        "hora_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "http": estado,
        "metodo": metodo if metodo in ("GET", "POST") else "otro",
        "recurso": "indice" if ruta.rstrip("/") == "/cadiz" else "otro",
        "senal": senal,
    }
    tipo = re.fullmatch(r"/cadiz/(resultados-club|delegacion-competicion)-([0-9]{1,9})/[^/]+/?", ruta)
    if tipo:
        datos["recurso"] = "ficha" if tipo[1] == "resultados-club" else "competicion"
        datos["id_recurso"] = int(tipo[2])

    # Una referencia de tránsito permite localizar la respuesta, no atribuir el rechazo.
    ray = cabeceras.get("cf-ray", "").strip()
    if re.fullmatch(r"[a-fA-F0-9]{16,32}(?:-[A-Z]{3})?", ray):
        datos["cf_ray"] = ray
    codigo = cabeceras.get("cf-error-code", "").strip()
    if re.fullmatch(r"[0-9]{3,4}", codigo):
        datos["cf_error_code"] = int(codigo)
    solicitud = cabeceras.get("x-request-id", "").strip()
    if re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", solicitud):
        datos["x_request_id"] = solicitud
    return datos


def informar(datos, hasta, retry_after):
    """Un único informe al gestionar la excepción, tras guardar la pausa compartida."""
    datos = {**datos, "retry_after": retry_after, "pausa_hasta_utc": hasta.isoformat()}
    print("DIAGNOSTICO_FAB " + json.dumps(datos, ensure_ascii=True, sort_keys=True))
    if destino := os.environ.get("GITHUB_STEP_SUMMARY"):
        try:
            with open(destino, "a", encoding="utf-8") as salida:
                salida.write("\n### Diagnóstico de acceso a la FAB\n\n")
                salida.write(f"**HTTP {datos['http']}** · {datos['metodo']} · {datos['recurso']} "
                             f"{datos.get('id_recurso', '')} · {datos['hora_utc']}\n\n")
                salida.write(SENALES[datos["senal"]] + "\n\n")
                for clave, nombre in (("cf_ray", "CF-Ray"), ("cf_error_code", "CF-Error-Code"),
                                      ("x_request_id", "X-Request-ID")):
                    if clave in datos:
                        salida.write(f"- {nombre} `{datos[clave]}`\n")
                salida.write(f"- Retry-After `{retry_after}`\n- Pausa hasta `{hasta.isoformat()}`\n\n")
        except OSError:
            print("El diagnóstico de la FAB está disponible sólo en el registro del turno.")
