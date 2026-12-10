"""Copia local de las tablas públicas FAB. Sin red, configuración de CLUB ni credenciales."""

import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

APPLICATION_ID = 0x46414231  # FAB1
VERSION = 1
ESQUEMA_D1 = (Path(__file__).resolve().parents[1] / 'sql' / 'copia_publica_sqlite.sql').read_text(encoding='utf-8')
ESQUEMA = f'PRAGMA application_id = {APPLICATION_ID};\nPRAGMA user_version = {VERSION};\n' + ESQUEMA_D1

COLUMNAS = {
    'clubs': ('id', 'slug'),
    'club_team_aliases': ('id', 'club_id', 'team_name', 'is_primary', 'priority'),
    'competitions': ('id', 'name', 'season'),
    'comp_categories': ('id', 'competition_id', 'name'),
    'comp_groups': ('id', 'category_id', 'name', 'phase'),
    'matches': ('id', 'group_id', 'jornada', 'fecha', 'hora', 'local', 'visitante', 'marcador_local',
                'marcador_visitante', 'pabellon', 'es_resultado', 'estado', 'match_key'),
    'standings': ('id', 'group_id', 'equipo', 'posicion', 'partidos_jugados', 'partidos_ganados',
                  'partidos_perdidos', 'puntos_favor', 'puntos_contra', 'diferencia', 'puntos'),
}
BOOLEANOS = {'es_resultado', 'is_primary'}
ENTEROS = {'priority', 'marcador_local', 'marcador_visitante', *COLUMNAS['standings'][3:]}


@contextmanager
def archivo_nuevo(destino):
    """El enlace publica el archivo terminado y falla si otro proceso ganó la carrera."""
    with NamedTemporaryFile(dir=destino.parent, delete=False) as archivo:
        temporal = Path(archivo.name)
    try:
        yield temporal
        os.link(temporal, destino)
    finally:
        temporal.unlink(missing_ok=True)


def comprobar_valores(fila, columnas):
    if not isinstance(fila, dict) or set(fila) - set(columnas) or set(columnas) - {'match_key'} - set(fila):
        raise ValueError('columnas inesperadas o incompletas')
    for nombre in columnas:
        valor = fila.get(nombre)
        if valor is None:
            continue  # La tabla exige por separado las claves y los campos obligatorios.
        if nombre in BOOLEANOS:
            valido = type(valor) is bool
        elif nombre in ENTEROS:
            valido = type(valor) is int and -(2**31) <= valor < 2**31
        else:
            valido = isinstance(valor, str) and '\0' not in valor
            if valido and (nombre == 'id' or nombre.endswith('_id')):
                valido = str(UUID(valor)) == valor
        if not valido:
            raise ValueError(f'valor no válido para {nombre}')


def leer_json(archivo):
    def objeto(pares):
        resultado = dict(pares)
        if len(pares) != len(resultado):
            raise ValueError('clave JSON repetida')
        return resultado
    with archivo.open(encoding='utf-8') as entrada:
        return json.load(entrada, object_pairs_hook=objeto)


def filas(db, tabla):
    columnas = ','.join(COLUMNAS[tabla])
    return db.execute(f'SELECT {columnas} FROM {tabla} ORDER BY id')


def huella_fila(tabla, fila):
    valores = [bool(v) if c in BOOLEANOS and v is not None else v
               for c, v in zip(COLUMNAS[tabla], fila) if c != 'match_key']
    # jsonb_build_array(...)::text en 007: separador coma-espacio, texto UTF-8.
    contenido = json.dumps(valores, ensure_ascii=False).encode('utf-8')
    return hashlib.md5(contenido, usedforsecurity=False).hexdigest().encode('ascii')


def manifiesto_local(db):
    def huella():
        return hashlib.md5(usedforsecurity=False)

    dimensiones = {}
    for tabla in ('clubs', 'club_team_aliases', 'competitions', 'comp_categories', 'comp_groups'):
        digest = huella()
        for fila in filas(db, tabla):
            digest.update(huella_fila(tabla, fila))
        dimensiones[tabla] = digest.hexdigest()
    grupos = {id_: huella() for id_, in db.execute('SELECT id FROM comp_groups')}
    for tabla, tipo in [('matches', b'm'), ('standings', b's')]:
        for fila in filas(db, tabla):
            grupos[fila[1]].update(tipo + huella_fila(tabla, fila))
    return {'version': 1, 'dimensiones': dimensiones, 'grupos': {g: h.hexdigest() for g, h in grupos.items()}}


def crear(directorio, destino, manifiesto=None):
    with archivo_nuevo(destino) as temporal, closing(sqlite3.connect(temporal)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript(ESQUEMA)
        with db:
            for tabla, columnas in COLUMNAS.items():
                registros = leer_json(directorio / f'{tabla}.json')
                if not isinstance(registros, list):
                    raise ValueError(f'{tabla}: se esperaba un array')
                if not registros and tabla in ('clubs', 'matches'):
                    raise ValueError(f'{tabla}: la edición no puede estar vacía')
                parametros = ','.join('?' for _ in columnas)
                consulta = f"INSERT INTO {tabla} ({','.join(columnas)}) VALUES ({parametros})"
                for indice, fila in enumerate(registros, 1):
                    try:
                        comprobar_valores(fila, columnas)
                        db.execute(consulta, [fila.get(c) for c in columnas])
                    except (ValueError, sqlite3.IntegrityError) as error:
                        raise ValueError(f'{tabla}, fila {indice}: {error}') from error
            if manifiesto is not None and manifiesto_local(db) != leer_json(manifiesto):
                raise ValueError('La edición no coincide con el manifiesto público de CENTRAL')


def literal_sql(valor):
    if valor is None:
        return 'NULL'
    if isinstance(valor, int):
        return str(valor)
    if '\n' in valor or '\r' in valor:
        return "CAST(X'" + valor.encode('utf-8').hex() + "' AS TEXT)"
    return "'" + valor.replace("'", "''") + "'"


def comprobar_copia(db):
    if (db.execute('PRAGMA application_id').fetchone()[0] != APPLICATION_ID
            or db.execute('PRAGMA user_version').fetchone()[0] != VERSION):
        raise ValueError('El archivo no es una copia pública FAB compatible')


def exportar_sql(origen, destino):
    with closing(sqlite3.connect(origen.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN')  # Una edición coherente si hay un revisor local activo.
        comprobar_copia(db)
        with archivo_nuevo(destino) as temporal, temporal.open('w', encoding='utf-8', newline='\n') as salida:
            salida.write(ESQUEMA_D1)
            for tabla, columnas in COLUMNAS.items():
                if db.execute(f'PRAGMA foreign_key_check({tabla})').fetchone():
                    raise ValueError(f'{tabla}: referencia ausente')
                for fila in filas(db, tabla):
                    sentencia = f"INSERT INTO {tabla} ({','.join(columnas)}) VALUES ({','.join(map(literal_sql, fila))});\n"
                    if len(sentencia.encode('utf-8')) > 100_000:
                        raise ValueError(f'{tabla}: una fila supera el límite por sentencia de D1')
                    salida.write(sentencia)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    comandos = parser.add_subparsers(dest='comando', required=True)
    crear_cli = comandos.add_parser('crear', help='importar siete arrays JSON en una copia SQLite nueva')
    crear_cli.add_argument('directorio', type=Path)
    crear_cli.add_argument('destino', type=Path)
    crear_cli.add_argument('--manifiesto', type=Path, help='cotejar integridad con fab_manifiesto_publico()')
    sql_cli = comandos.add_parser('sql', help='exportar los siete conjuntos públicos a SQL para una D1 vacía')
    sql_cli.add_argument('origen', type=Path)
    sql_cli.add_argument('destino', type=Path)
    args = parser.parse_args()
    try:
        if args.comando == 'crear':
            crear(args.directorio, args.destino, args.manifiesto)
        else:
            exportar_sql(args.origen, args.destino)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
