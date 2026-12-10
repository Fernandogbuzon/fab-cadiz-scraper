"""Confirma pendientes en una copia SQLite pública con una ficha de ADESA preparada localmente."""
import argparse
from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import sys

RAIZ = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(RAIZ))

from copia_ficha_club import CopiaInvalida, MAX_BYTES_COPIA, preparar_lote
from scraper_common import es_equipo_del_club, fecha_iso
from scraper_schedule import ACTIVE_STATES, MADRID, kickoff_at, utc_now
from scripts.copia_publica import comprobar_copia


def partidos_del_club(db, config):
    aliases = {fila[0] for fila in db.execute("""
        SELECT a.team_name FROM club_team_aliases a JOIN clubs c ON c.id=a.club_id
        WHERE c.slug=?
    """, (config["team_slug"],))}
    if not aliases:
        raise CopiaInvalida("El club configurado no tiene equipos en la copia pública.")
    # Incluir también los que ya tienen acta y los cancelados para detectar una
    # identidad ambigua aunque una sola de las dos filas esté pendiente.
    partidos = {}
    for fila in db.execute("""
        SELECT m.id, m.group_id, m.fecha, m.hora, m.jornada, m.local, m.visitante,
               m.marcador_local, m.marcador_visitante, m.es_resultado, m.estado,
               g.name AS grupo, g.phase AS fase, ca.name AS categoria,
               co.name AS competicion, co.season AS temporada
        FROM matches m JOIN comp_groups g ON g.id=m.group_id
        JOIN comp_categories ca ON ca.id=g.category_id
        JOIN competitions co ON co.id=ca.competition_id
        WHERE (?='auto' OR co.season=?)
    """, (config["season"], config["season"])):
        if any(es_equipo_del_club(fila[lado], config["team_name"]) for lado in ("local", "visitante")):
            partidos[fila["id"]] = dict(fila, inscrito=fila["local"] in aliases or fila["visitante"] in aliases)
    return partidos


def validar_marcadores(lote, partidos, ahora):
    """Comprueba alias, estado, tanteo y hora de cada partido vinculado a la ficha."""
    omitidos = 0
    nuevos = []
    for resultado in lote:
        p = partidos[resultado["id"]]
        if not p["inscrito"]:
            raise CopiaInvalida("El nombre del equipo no coincide con los inscritos del club en SQLite.")
        estado = (p["estado"] or "").strip().lower()
        previo = p["marcador_local"], p["marcador_visitante"]
        nuevo = resultado["marcador_local"], resultado["marcador_visitante"]
        if estado == "finalizado" and p["es_resultado"] == 1 and previo == nuevo:
            omitidos += 1
            continue
        if estado not in ACTIVE_STATES or p["es_resultado"] != 0 or previo != (None, None):
            raise CopiaInvalida("El encuentro ya tiene un marcador o su estado no permite confirmarlo.")
        inicio = kickoff_at(p)
        cierre = resultado["finalizado_explicito"]
        if inicio:
            demasiado_pronto = inicio > ahora or (not cierre and inicio > ahora - timedelta(hours=2))
        else:
            dia = fecha_iso(p["fecha"])
            hoy = ahora.astimezone(MADRID).date().isoformat()
            demasiado_pronto = not dia or dia > hoy or (dia == hoy and not cierre)
        if demasiado_pronto:
            raise CopiaInvalida("El horario del encuentro aún no permite confirmarlo.")
        nuevos.append(resultado)
    return nuevos, omitidos


def aplicar(base, html, config, *, ahora=None):
    ahora = ahora or utc_now()
    with closing(sqlite3.connect(base.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        comprobar_copia(db)
        partidos = partidos_del_club(db, config)
        lote, omitidos = preparar_lote(html, partidos.values(), config, incluir_cierre=True)
        nuevos, repetidos = validar_marcadores(lote, partidos, ahora)
        omitidos += repetidos
        for resultado in nuevos:
            cursor = db.execute("""
                UPDATE matches SET marcador_local=:marcador_local, marcador_visitante=:marcador_visitante,
                    es_resultado=1, estado='finalizado'
                WHERE id=:id AND group_id=:group_id AND fecha=:fecha AND local=:local AND visitante=:visitante
                  AND es_resultado=0 AND marcador_local IS NULL AND marcador_visitante IS NULL
            """, resultado)
            if cursor.rowcount != 1:
                raise CopiaInvalida("La identidad o el estado del partido han cambiado.")
    return len(nuevos), omitidos


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, help="Copia pública SQLite local existente")
    parser.add_argument("fragmento", type=Path, help="HTML de scripts/preparar_ficha_club.py")
    args = parser.parse_args()
    try:
        with args.fragmento.open("rb") as entrada:
            datos = entrada.read(MAX_BYTES_COPIA + 1)
        if len(datos) > MAX_BYTES_COPIA:
            raise CopiaInvalida("El fragmento supera los 40.000 bytes.")
        config = json.loads((RAIZ / "team_config.json").read_text(encoding="utf-8"))
        nuevos, omitidos = aplicar(args.base, datos.decode("utf-8"), config)
    except CopiaInvalida as error:
        parser.exit(1, f"No se ha aplicado el lote. {error}\n")
    except (OSError, sqlite3.Error, UnicodeError, ValueError, KeyError):
        parser.exit(1, "No se pudo leer o actualizar la copia pública local.\n")
    print(f"Ficha oficial guardada de {config['club_results_url']}. "
          f"{nuevos} marcadores confirmados en SQLite, {omitidos} sin cambios.")


if __name__ == "__main__":
    main()
