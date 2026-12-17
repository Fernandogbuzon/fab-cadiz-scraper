"""Publica actas de otros clubes presentes en el calendario de la ficha oficial de ADESA."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import date, timedelta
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
from scripts.alias_ficha_provincial import resolver_alias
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


def _cruce(grupo, jornada, local, visitante):
    return grupo, jornada, tuple(sorted((local, visitante)))


def _observaciones(filas):
    # Dos filas para la misma pareja y jornada son ambiguas incluso con otra fecha o la localía invertida.
    vistas = {}
    for grupo, jornada, local, visitante, _, fila in filas:
        clave_fila = _cruce(grupo, jornada, local, visitante)
        vistas[clave_fila] = None if clave_fila in vistas else fila
    return vistas


def _repeticiones(filas):
    return Counter((grupo, equipo, clave) for grupo, jornada, local, visitante, dia, _ in filas
                   for equipo in (local, visitante) for clave in (jornada, dia))


def _fecha_rectificable(db, partido, dia, hoy):
    # Sólo una fecha provisional de CENTRAL sin hora, ya pasada, y una rectificación
    # de hasta siete días. La ficha no acredita ni otra hora ni un cambio de pista.
    anterior = partido["fecha_iso"]
    if (not anterior or anterior >= hoy or dia >= hoy or partido["hora"]
            or partido["origen_horario"] != "central" or not partido["ronda"].startswith("jornada-")
            or abs((date.fromisoformat(dia) - date.fromisoformat(anterior)).days) > 7):
        return False
    return not db.execute(
        """SELECT 1 FROM encuentros WHERE group_id=? AND id<>?
           AND (fecha_iso=? OR ronda=?) AND
           (equipo_local IN (?,?) OR equipo_visitante IN (?,?)) LIMIT 1""",
        (partido["group_id"], partido["id"], dia, partido["ronda"],
         partido["equipo_local"], partido["equipo_visitante"],
         partido["equipo_local"], partido["equipo_visitante"]),
    ).fetchone()


def aplicar(base, lote, config, *, ahora=None, anterior=None):
    filas = validar_lote(lote, config)
    actuales = _observaciones(filas)
    anteriores = validar_lote(anterior, config) if anterior is not None else []
    previas = _observaciones(anteriores)
    repeticiones = _repeticiones(filas) | _repeticiones(anteriores)
    ahora = ahora or utc_now()
    hoy = ahora.astimezone(MADRID).date().isoformat()
    nuevos = discrepantes = omitidos = 0
    with closing(sqlite3.connect(base.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        if [fila[0] for fila in db.execute("SELECT nombre FROM temporada")] != [lote["temporada"]]:
            raise ValueError("La ficha corresponde a otra edición provincial.")
        alias = resolver_alias(db, lote["temporada"], filas) if previas else {}
        # No se presupone que una fila conserve su posición entre dos lecturas.
        alias_previos = {
            _cruce(*anteriores[i][:4]): resuelta
            for i, resuelta in resolver_alias(db, lote["temporada"], anteriores).items()
        } if alias else {}
        for indice, (grupo, jornada, local, visitante, dia, fila) in enumerate(filas):
            cruce = _cruce(grupo, jornada, local, visitante)
            if actuales[cruce] is None or dia > hoy:
                omitidos += 1
                continue
            repetida = previas.get(cruce) == fila and all(
                repeticiones[grupo, equipo, campo] == 1
                for equipo in (local, visitante) for campo in (jornada, dia)
            )
            if indice in alias:
                if not repetida or dia >= hoy or alias_previos.get(cruce) != alias[indice]:
                    omitidos += 1
                    continue
                fila = alias[indice]
                _, local, visitante = identidad(fila)
            partido = db.execute(
                """SELECT e.*, g.url FROM encuentros e JOIN grupos g ON g.id=e.group_id
                WHERE g.clave=? AND e.ronda=? AND e.equipo_local=? AND e.equipo_visitante=?""",
                (grupo, jornada, local, visitante),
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
            cambio_fecha = partido["fecha_iso"] != dia
            if cambio_fecha and (not repetida or indice in alias or not _fecha_rectificable(db, partido, dia, hoy)):
                omitidos += 1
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
                origen_marcador='fab', url_marcador=?, fecha=?, fecha_iso=?, origen_horario=?
                WHERE id=? AND origen_marcador IS NULL AND marcador_local IS NULL AND marcador_visitante IS NULL""",
                (*puntos, lote["fuente"], fila["fecha"] if cambio_fecha else partido["fecha"], dia,
                 "fab" if cambio_fecha else partido["origen_horario"], partido["id"]),
            )
            nuevos += 1
    return nuevos, discrepantes, omitidos


def preparar_edicion(datos, archivo, config, *, anterior=None):
    lote = json.loads(leer_limitado(archivo, MAX_LOTE))
    previa = None
    if anterior is not None and anterior.is_file() and not anterior.samefile(archivo):
        try:
            candidata = json.loads(leer_limitado(anterior, MAX_LOTE))
            validar_lote(candidata, config)
            previa = candidata
        except (ValueError, OSError):
            print("Ficha anterior no válida. Se exigirán las coincidencias exactas.")
    with TemporaryDirectory() as tmp:
        base = Path(tmp) / "temporada.sqlite"
        restaurar(datos, base, config["season"])
        nuevos, discrepantes, omitidos = aplicar(base, lote, config, anterior=previa)
        if nuevos:
            publicar(datos, base, config["season"])
    return nuevos, discrepantes, omitidos


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--datos", type=Path, required=True)
    parser.add_argument("--archivo", type=Path, required=True)
    parser.add_argument("--anterior", type=Path, help="ficha validada de otro turno de la misma temporada")
    args = parser.parse_args()
    try:
        config = json.loads((Path(__file__).resolve().parents[1] / "team_config.json").read_text())
        nuevos, discrepantes, omitidos = preparar_edicion(args.datos, args.archivo, config, anterior=args.anterior)
    except (OSError, EOFError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"No se completó el cotejo de la ficha provincial. {error}\n")
    print(
        f"Ficha provincial: {nuevos} marcadores nuevos. Actas discrepantes conservadas: {discrepantes}. Filas sin confirmar: {omitidos}."
    )
