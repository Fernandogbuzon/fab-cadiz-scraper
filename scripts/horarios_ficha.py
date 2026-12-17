"""Observaciones deportivas para cotejar la agenda de ADESA sin otra consulta a la FAB."""
from collections import Counter
from datetime import date, timedelta
from hashlib import sha256
import json
from urllib.parse import unquote, urlsplit

from scraper_common import CONTACTO, es_equipo_del_club, fecha_iso, marcador_confirmado, slugify
from scraper_schedule import MADRID, kickoff_at


def huella_encuentro(temporada, referencia, fila):
    """Incluye la jornada completa y la localía. Fecha y hora son los datos a contrastar."""
    etiquetas = [" ".join(fila[c].casefold().split()) for c in ("jornada", "local", "visitante")]
    identidad = [temporada, *referencia, *etiquetas]
    return sha256(json.dumps(identidad, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def observaciones(grupos, config, ahora):
    competiciones = set()
    for url in config["competitions"]:
        partes = urlsplit(url).path.strip("/").split("/")
        competiciones.add((partes[-2].removeprefix("delegacion-competicion-"), slugify(unquote(partes[-1]))))
    hoy = ahora.astimezone(MADRID).date()
    inicio, fin = (anio + "-07-01" for anio in config["season"].split("-"))
    citas = []
    for referencia, filas in grupos.items():
        if referencia[:2] not in competiciones or not all(referencia):
            continue
        jornadas = Counter(" ".join(f["jornada"].casefold().split()) for f in filas)
        for fila in filas:
            dia = fecha_iso(fila["fecha"])
            if not inicio <= dia < fin or abs((date.fromisoformat(dia) - hoy).days) > 14:
                continue
            if (not fila["jornada"] or jornadas[" ".join(fila["jornada"].casefold().split())] != 1
                    or sum(es_equipo_del_club(fila[k], config["team_name"]) for k in ("local", "visitante")) != 1
                    or any(not fila[k] or CONTACTO.search(fila[k]) for k in ("local", "visitante", "jornada"))):
                continue
            cita = {"huella": huella_encuentro(config["season"], referencia, fila), "fecha": dia}
            hora = kickoff_at(fila)
            if hora:
                cita["hora"] = hora.astimezone(MADRID).strftime("%H:%M")
            if (marcador_confirmado(fila) and dia <= hoy.isoformat() and (not hora or hora <= ahora)
                    and (dia < hoy.isoformat() or fila.get("finalizado_explicito") is True
                         or (hora and hora <= ahora - timedelta(hours=2)))):
                cita["marcador"] = [fila["marcador_local"], fila["marcador_visitante"]]
            citas.append(cita)
    return citas
