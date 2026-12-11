"""Publica actas de otros clubes presentes en el calendario de la ficha oficial de ADESA."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scraper_common import es_equipo_del_club, fecha_iso, marcador_confirmado, slugify
from scraper_schedule import ACTIVE_STATES, MADRID, kickoff_at, utc_now
from scripts.publicar_temporada_web import leer_limitado, publicar, restaurar
from scripts.temporada_provincial import clave, identidad, texto_federativo, url_oficial


MAX_LOTE = 3 * 1024 * 1024
CONTEXTO = ("competicion", "categoria", "fase", "grupo")
TEXTOS = (*CONTEXTO, "url_competicion", "jornada", "fecha", "local", "visitante")
CAMPOS = {*TEXTOS, "marcador_local", "marcador_visitante", "finalizado_explicito"}


def validar_lote(lote, config):
    if (
        not isinstance(lote, dict)
        or set(lote) != {"version", "temporada", "fuente", "partidos"}
        or type(lote["version"]) is not int
        or lote["version"] != 1
        or lote["temporada"] != config["season"]
        or lote["fuente"] != config["club_results_url"]
        or not isinstance(lote["partidos"], list)
        or len(lote["partidos"]) > 5000
    ):
        raise ValueError("Versión, temporada, fuente o tamaño de la ficha provincial incorrectos.")
    url_oficial(lote["fuente"], "resultados-club")
    inicio, fin = (anio + "-07-01" for anio in config["season"].split("-"))
    filas = []
    for fila in lote["partidos"]:
        if (
            not isinstance(fila, dict)
            or set(fila) != CAMPOS
            or any(
                not isinstance(fila[campo], str)
                or not fila[campo].strip()
                or len(fila[campo]) > 500
                or not fila[campo].isprintable()
                or "<" in fila[campo]
                or ">" in fila[campo]
                for campo in TEXTOS
            )
            or type(fila["finalizado_explicito"]) is not bool
        ):
            raise ValueError("Una fila no cumple el formato de resultados deportivos.")
        url = fila["url_competicion"]
        if url not in config["competitions"] or slugify(fila["competicion"]) != slugify(
            unquote(urlsplit(url).path.split("/")[-1])
        ):
            raise ValueError("La competición de la ficha no corresponde a una URL configurada.")
        url_oficial(url, "delegacion-competicion")
        if any(es_equipo_del_club(fila[campo], config["team_name"]) for campo in ("local", "visitante")):
            raise ValueError("Los partidos de ADESA requieren confirmación de CLUB.")
        dia = fecha_iso(fila["fecha"])
        if not inicio <= dia < fin or not marcador_confirmado(dict(fila, es_resultado=True)):
            raise ValueError("Fecha fuera de temporada, marcador inválido o sin cierre.")
        grupo = clave(*(fila[campo] for campo in CONTEXTO))
        ronda, local, visitante = identidad(fila)
        filas.append((grupo, ronda, local, visitante, dia, fila))
    return filas


def aplicar(base, lote, config, *, ahora=None):
    filas = validar_lote(lote, config)
    # Una segunda fila de la misma pareja y jornada hace ambigua la atribución, incluso
    # si intercambia casa/visitante o declara otra fecha o tanteo.
    cruces = Counter(
        (grupo, jornada, tuple(sorted((local, visitante)))) for grupo, jornada, local, visitante, _, _ in filas
    )
    ahora = ahora or utc_now()
    hoy = ahora.astimezone(MADRID).date().isoformat()
    nuevos = discrepantes = omitidos = 0
    with closing(sqlite3.connect(base.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        if [fila[0] for fila in db.execute("SELECT nombre FROM temporada")] != [lote["temporada"]]:
            raise ValueError("La ficha corresponde a otra edición provincial.")
        for grupo, jornada, local, visitante, dia, fila in filas:
            if cruces[grupo, jornada, tuple(sorted((local, visitante)))] != 1 or dia > hoy:
                omitidos += 1
                continue
            partido = db.execute(
                """SELECT e.*, g.url FROM encuentros e JOIN grupos g ON g.id=e.group_id
                WHERE g.clave=? AND e.ronda=? AND e.equipo_local=? AND e.equipo_visitante=? AND e.fecha_iso=?""",
                (grupo, jornada, local, visitante, dia),
            ).fetchone()
            if (
                not partido
                or (
                    partido["url"]
                    and url_oficial(fila["url_competicion"], "delegacion-competicion") != partido["url"]
                )
                or any(
                    texto_federativo(partido[campo]) != texto_federativo(fila[campo])
                    for campo in ("jornada", "local", "visitante")
                )
            ):
                omitidos += 1
                continue
            puntos = (fila["marcador_local"], fila["marcador_visitante"])
            if partido["origen_marcador"] is not None:
                if puntos != (partido["marcador_local"], partido["marcador_visitante"]):
                    discrepantes += 1
                continue
            inicio = kickoff_at(dict(partido))
            cierre = fila["finalizado_explicito"]
            if (
                partido["estado"] not in ACTIVE_STATES
                or (inicio and (inicio > ahora or (not cierre and inicio > ahora - timedelta(hours=2))))
                or (not inicio and dia == hoy and not cierre)
            ):
                omitidos += 1
                continue
            db.execute(
                """UPDATE encuentros SET marcador_local=?, marcador_visitante=?, estado='finalizado',
                origen_marcador='fab', url_marcador=? WHERE id=? AND origen_marcador IS NULL
                AND marcador_local IS NULL AND marcador_visitante IS NULL""",
                (*puntos, lote["fuente"], partido["id"]),
            )
            nuevos += 1
    return nuevos, discrepantes, omitidos


def preparar_edicion(datos, archivo, config):
    lote = json.loads(leer_limitado(archivo, MAX_LOTE))
    with TemporaryDirectory() as tmp:
        base = Path(tmp) / "temporada.sqlite"
        restaurar(datos, base, config["season"])
        nuevos, discrepantes, omitidos = aplicar(base, lote, config)
        if nuevos:
            publicar(datos, base, config["season"])
    return nuevos, discrepantes, omitidos


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--datos", type=Path, required=True)
    parser.add_argument("--archivo", type=Path, required=True)
    args = parser.parse_args()
    try:
        config = json.loads((Path(__file__).resolve().parents[1] / "team_config.json").read_text())
        nuevos, discrepantes, omitidos = preparar_edicion(args.datos, args.archivo, config)
    except (OSError, EOFError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"No se completó el cotejo de la ficha provincial. {error}\n")
    print(
        f"Ficha provincial: {nuevos} marcadores nuevos, {discrepantes} actas discrepantes conservadas y {omitidos} filas sin confirmar."
    )
