"""Exporta los resultados guardados en la captura provincial, por fecha de partido."""
import argparse
from contextlib import closing
import csv
from pathlib import Path
import sqlite3
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.copia_publica import archivo_nuevo


def exportar(base, destino):
    uri = base.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        filas = db.execute("""
            SELECT temporada, fecha_iso, fecha, hora, competicion, categoria, fase, grupo,
                   jornada, local, marcador_local, marcador_visitante, visitante,
                   origen_marcador, url_marcador, id
            FROM partidos
            WHERE es_resultado=1 AND marcador_local IS NOT NULL AND marcador_visitante IS NOT NULL
            ORDER BY NULLIF(fecha_iso, '') DESC, competicion, categoria, fase, grupo, jornada, local, id
        """)
        with archivo_nuevo(destino) as temporal, temporal.open("w", encoding="utf-8-sig", newline="") as salida:
            csv_salida = csv.writer(salida)
            csv_salida.writerow([campo[0] for campo in filas.description])
            total = 0
            for fila in filas:
                csv_salida.writerow(fila)
                total += 1
    return total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, help="captura de --temporada-sqlite")
    parser.add_argument("destino", type=Path, help="nuevo archivo CSV")
    args = parser.parse_args()
    try:
        total = exportar(args.base, args.destino)
    except (OSError, sqlite3.Error) as error:
        parser.exit(1, f"No se pudo exportar la temporada. {error}\n")
    print(f"{total} resultados exportados.")


if __name__ == "__main__":
    main()
