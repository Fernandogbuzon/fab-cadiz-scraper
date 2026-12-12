"""Pausa compartida por los lectores de la FAB después de una restricción del origen."""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

from diagnostico_fab import informar


UTC = timezone.utc


def _interpretar_espera(retry_after, ahora=None):
    """Calcula el vencimiento y una indicación publicable sin copiar la cabecera recibida."""
    ahora = (ahora or datetime.now(UTC)).astimezone(UTC)
    valor = (retry_after or "").strip()
    if re.fullmatch(r"[0-9]+", valor):
        try:
            segundos = int(valor)
            return ahora + timedelta(seconds=segundos), f"{segundos} s"
        except (OverflowError, ValueError):
            return datetime.max.replace(tzinfo=UTC), "fuera de rango"
    if valor:
        try:
            fecha = parsedate_to_datetime(valor)
            if fecha.tzinfo is None:
                fecha = fecha.replace(tzinfo=UTC)
            fecha = fecha.astimezone(UTC)
            return max(ahora, fecha), fecha.isoformat()
        except (TypeError, ValueError, OverflowError):
            pass
    return ahora + timedelta(hours=4), "inválido" if valor else "ausente"


def fin_pausa(retry_after, *, ahora=None):
    """Interpreta Retry-After en segundos o como fecha HTTP. Sin indicación se esperan cuatro horas."""
    return _interpretar_espera(retry_after, ahora)[0]


def leer_pausa(ruta):
    if not ruta.exists():
        return None
    datos = json.loads(ruta.read_text(encoding="utf-8"))
    if not isinstance(datos, dict) or set(datos) != {"hasta"} or not isinstance(datos["hasta"], str):
        raise ValueError("Marca de pausa FAB inválida.")
    fecha = datetime.fromisoformat(datos["hasta"])
    if fecha.tzinfo is None:
        raise ValueError("La marca de pausa FAB carece de zona horaria.")
    return fecha.astimezone(UTC)


def registrar_restriccion(retry_after, *, diagnostico=None):
    hasta, indicacion = _interpretar_espera(retry_after)
    archivo = os.environ.get("FAB_PAUSA_ARCHIVO")
    if archivo:
        ruta = Path(archivo)
        anterior = leer_pausa(ruta)
        if anterior:
            hasta = max(anterior, hasta)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=ruta.parent, delete=False) as salida:
            temporal = Path(salida.name)
            json.dump({"hasta": hasta.isoformat()}, salida)
        try:
            temporal.replace(ruta)
        finally:
            temporal.unlink(missing_ok=True)
        if destino := os.environ.get("GITHUB_ENV"):
            with open(destino, "a", encoding="utf-8") as entorno:
                entorno.write("FAB_PAUSA_NUEVA=true\n")
    cabecera = "La FAB incluyó Retry-After." if (retry_after or "").strip() else (
        "La FAB no indicó Retry-After. La espera predeterminada del scraper es de cuatro horas."
    )
    print(f"Consultas aplazadas hasta {hasta.isoformat()}. {cabecera}")
    if diagnostico is not None:
        informar(diagnostico, hasta, indicacion)
    return hasta


def comprobar():
    ruta = Path(os.environ.get("FAB_PAUSA_ARCHIVO", ".fab-pausa.json"))
    hasta = leer_pausa(ruta)
    permitido = hasta is None or datetime.now(UTC) >= hasta
    mensaje = "Sin pausa vigente en el registro de la FAB." if permitido else f"Consulta aplazada hasta {hasta.isoformat()}."
    print(mensaje)
    if resumen := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(resumen, "a", encoding="utf-8") as salida:
            salida.write(mensaje + "\n")
    if destino := os.environ.get("GITHUB_OUTPUT"):
        with open(destino, "a", encoding="utf-8") as salida:
            salida.write(f"permitido={str(permitido).lower()}\n")


if __name__ == "__main__":
    if sys.argv[1:] != ["comprobar"]:
        sys.exit("Uso: python pausa_fab.py comprobar")
    try:
        comprobar()
    except (OSError, ValueError, OverflowError):
        sys.exit("No se pudo verificar la pausa de la FAB. Se omite la consulta.")
