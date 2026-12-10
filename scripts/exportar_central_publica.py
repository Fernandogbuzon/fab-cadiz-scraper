"""Exporta el catálogo deportivo público y su manifiesto en una sola lectura de PostgreSQL."""
import argparse
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from copia_publica import COLUMNAS


def consulta_exportacion():
    # Los nombres son constantes del esquema del respaldo. Una única sentencia
    # SELECT ve la misma instantánea para las siete tablas y sus huellas.
    campos = ["'manifiesto', public.fab_manifiesto_publico()"]
    for tabla, columnas in COLUMNAS.items():
        proyeccion = ", ".join(columnas)
        campos.append(
            f"'{tabla}', (select coalesce(json_agg(f order by f.id), '[]'::json) "
            f"from (select {proyeccion} from public.{tabla}) f)"
        )
    return "select json_build_object(\n" + ",\n".join(campos) + "\n);"


def exportar(destino):
    destino = Path(destino).absolute()
    if destino.exists():
        raise FileExistsError(f"El directorio de salida ya existe: {destino}")
    # Las credenciales y el TLS los proporciona la configuración libpq del
    # operador. No pasar URL con contraseña en los argumentos del proceso.
    resultado = subprocess.run(
        ["psql", "-X", "--no-password", "-qAt", "-v", "ON_ERROR_STOP=1",
         "-c", consulta_exportacion()],
        env={**os.environ, "PGCLIENTENCODING": "UTF8"},
        stdout=subprocess.PIPE, check=True,
    )
    datos = json.loads(resultado.stdout)
    if set(datos) != {*COLUMNAS, "manifiesto"} or not isinstance(datos["manifiesto"], dict):
        raise ValueError("Instantánea sin el catálogo y el manifiesto completos.")
    with TemporaryDirectory(dir=destino.parent) as temporal:
        preparado = Path(temporal) / "exportacion"
        preparado.mkdir(mode=0o700)
        for nombre, filas in datos.items():
            if nombre in COLUMNAS and not isinstance(filas, list):
                raise ValueError(f"{nombre} no contiene un array.")
            (preparado / f"{nombre}.json").write_text(
                json.dumps(filas, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
            )
        preparado.rename(destino)
    return {tabla: len(datos[tabla]) for tabla in COLUMNAS}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directorio", type=Path, help="Nuevo directorio de salida")
    try:
        conteos = exportar(parser.parse_args().directorio)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"No se ha publicado la exportación: {error}\n")
    print(", ".join(f"{tabla}={filas}" for tabla, filas in conteos.items()))
