"""Añade a la edición provincial sólo los marcadores ya recibidos por CLUB en esta ejecución."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marcadores_club import jornada_compatible
from scraper_common import es_equipo_del_club, slugify
from scraper_schedule import utc_now
from scripts.aplicar_ficha_sqlite import validar_marcadores
from scripts.publicar_temporada_web import leer_limitado, publicar, restaurar
from scripts.temporada_provincial import url_oficial

IDENTIDAD = ("id", "group_id", "fecha", "jornada", "local", "visitante")
CAMPOS = {*IDENTIDAD, "jornada_fab", "marcador_local", "marcador_visitante", "fuente", "finalizado_explicito"}


def aplicar(base, recibos, config):
    with closing(sqlite3.connect(base.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        partidos = {}
        for r in recibos:
            if not isinstance(r, dict) or set(r) != CAMPOS or any(
                not isinstance(r[k], str) or not r[k].strip() for k in (*IDENTIDAD, "jornada_fab", "fuente")
            ):
                raise ValueError("Recibo incompleto.")
            if r["id"] in partidos or not jornada_compatible(r, {"jornada": r["jornada_fab"]}):
                raise ValueError("Identidad repetida o jornada diferente en la fuente.")
            ml, mv = r["marcador_local"], r["marcador_visitante"]
            if (not all(type(v) is int and 0 <= v <= 999 for v in (ml, mv))
                    or type(r["finalizado_explicito"]) is not bool
                    or ml == mv == 0 and not r["finalizado_explicito"]):
                raise ValueError("Tanteo inválido o sin cierre.")
            p = db.execute("SELECT * FROM partidos WHERE id=?", (r["id"],)).fetchone()
            if p is None or any(p[k] != r[k] for k in IDENTIDAD) or p["temporada"] != config["season"]:
                raise ValueError("El recibo no corresponde al partido de esta edición.")
            fuente = r["fuente"]
            if fuente == config["club_results_url"]:
                url_oficial(fuente, "resultados-club")
            elif fuente in config["competitions"] and slugify(p["competicion"]) == slugify(unquote(urlsplit(fuente).path.split("/")[-1])):
                url_oficial(fuente, "delegacion-competicion")
            else:
                raise ValueError("Fuente ajena a la ficha o a la competición del partido.")
            # CLUB ya cotejó su inscripción al aceptar el resultado. Revisar además
            # la marca del club para que el lote rápido sólo pueda completar ADESA.
            partidos[r["id"]] = dict(p, inscrito=any(es_equipo_del_club(r[k], config["team_name"]) for k in ("local","visitante")))

        nuevos, _ = validar_marcadores(recibos, partidos, utc_now())
        db.executemany("""UPDATE encuentros SET marcador_local=:marcador_local, marcador_visitante=:marcador_visitante,
            estado='finalizado', origen_marcador='fab', url_marcador=:fuente WHERE id=:id""", nuevos)
        return len(nuevos)


def preparar_edicion(datos, archivo, config):
    lote = json.loads(leer_limitado(archivo, 256 * 1024))
    if (not isinstance(lote, dict) or set(lote) != {"temporada", "recibos"} or lote["temporada"] != config["season"]
            or not isinstance(lote["recibos"], list) or not 1 <= len(lote["recibos"]) <= 512):
        raise ValueError("Temporada o tamaño de lote incorrectos.")
    with TemporaryDirectory() as tmp:
        base = Path(tmp) / "temporada.sqlite"
        restaurar(datos, base, config["season"])
        nuevos = aplicar(base, lote["recibos"], config)
        if nuevos:
            publicar(datos, base, config["season"])
        return nuevos


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--datos", type=Path, required=True)
    parser.add_argument("--archivo", type=Path, required=True)
    args = parser.parse_args()
    try:
        config = json.loads((Path(__file__).resolve().parents[1] / "team_config.json").read_text())
        total = preparar_edicion(args.datos, args.archivo, config)
    except (OSError, EOFError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"No se ha publicado el lote de CLUB. {error}\n")
    print(f"{total} marcadores nuevos en la edición provincial.")
