"""Prepara y restaura la edición pública de los resultados provinciales de Cádiz."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import gzip
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote
from uuid import UUID
from zoneinfo import ZoneInfo

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scraper_common import fecha_iso, slugify
from scraper_schedule import ACTIVE_STATES
from scripts.copia_publica import archivo_nuevo
from scripts.temporada_provincial import ESQUEMA, url_oficial


RESULTADOS = 'resultados.json'
SQLITE = 'temporada.sqlite.gz'
HUELLAS = 'huellas.json'
MAX_BASE = 64 * 1024 * 1024
MAX_FEED = 4 * 1024 * 1024
CAMPOS = ('id', 'group_id', 'fecha', 'fecha_iso', 'jornada', 'local', 'visitante', 'marcador_local',
          'marcador_visitante', 'competicion', 'categoria', 'fase', 'grupo', 'origen_marcador')


def serializar(datos):
    return (json.dumps(datos, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')


def leer_limitado(ruta, maximo):
    with ruta.open('rb') as archivo:
        datos = archivo.read(maximo + 1)
    if len(datos) > maximo:
        raise ValueError(f'El archivo {ruta.name} supera el límite de tamaño.')
    return datos


def carpeta_temporada(datos, temporada):
    m = re.fullmatch(r'(\d{4})-(\d{4})', temporada)
    if not m or int(m[1]) + 1 != int(m[2]):
        raise ValueError('Temporada inválida.')
    return datos / 'temporadas' / temporada


def esquema(db):
    return db.execute('SELECT type,name,sql FROM sqlite_schema ORDER BY type,name').fetchall()


def instantanea(origen, destino, temporada):
    """Reconstruye sólo las tablas públicas, evitando publicar páginas borradas o metadatos de SQLite."""
    if origen.stat().st_size > MAX_BASE:
        raise ValueError('La captura SQLite supera el límite.')
    with closing(sqlite3.connect(origen.resolve().as_uri() + '?mode=ro', uri=True)) as fuente, \
            closing(sqlite3.connect(destino)) as limpio, limpio:
        fuente.execute('PRAGMA trusted_schema=OFF')
        fuente.execute('BEGIN')
        limpio.execute('PRAGMA foreign_keys=ON')
        for sentencia in ESQUEMA:
            limpio.execute(sentencia)
        if esquema(fuente) != esquema(limpio):
            raise ValueError('El esquema no corresponde al almacén provincial público.')
        if fuente.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or fuente.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('La captura SQLite incumple la integridad de datos.')
        if fuente.execute('SELECT nombre FROM temporada').fetchall() != [(temporada,)]:
            raise ValueError('La base corresponde a otra temporada.')
        for tabla, orden in [('temporada', 'nombre'), ('grupos', 'id'), ('encuentros', 'id')]:
            filas = fuente.execute(f'SELECT * FROM {tabla} ORDER BY {orden}')
            parametros = ','.join('?' for _ in filas.description)
            limpio.executemany(f'INSERT INTO {tabla} VALUES ({parametros})', filas)


def inventario(base, temporada):
    inicio, fin = (ano + '-07-01' for ano in temporada.split('-'))
    hoy = datetime.now(ZoneInfo('Europe/Madrid')).date().isoformat()
    with closing(sqlite3.connect(base.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA trusted_schema=OFF')
        grupos = {}
        for g in db.execute('SELECT id, clave, url FROM grupos'):
            if g['url'] is not None:
                url_oficial(g['url'], 'delegacion-competicion')
            grupos[g['id']] = g['clave']
        if db.execute("""SELECT 1 FROM encuentros WHERE origen_horario NOT IN ('fab','central')
                         OR (url_marcador IS NOT NULL AND origen_marcador IS NOT 'fab') LIMIT 1""").fetchone():
            raise ValueError('La captura contiene una procedencia de horario o de marcador inesperada.')
        identidad = {p['id']: tuple(p)[1:] for p in db.execute(
            'SELECT id,group_id,match_key,ronda,equipo_local,equipo_visitante FROM encuentros')}
        resultados = []
        for p in db.execute('SELECT * FROM partidos WHERE es_resultado ORDER BY fecha_iso DESC, id'):
            fila = {k: p[k] for k in CAMPOS}
            if any(not isinstance(fila[k], str) or not fila[k].strip() or len(fila[k]) > 500
                   for k in CAMPOS if k not in ('marcador_local', 'marcador_visitante')):
                raise ValueError('Una identidad o un texto de partido no es válido.')
            if any(str(UUID(fila[k])) != fila[k] for k in ('id', 'group_id')):
                raise ValueError('Identificador de partido o grupo inválido.')
            if (p['estado'] != 'finalizado' or p['origen_marcador'] not in ('central', 'fab')
                    or fecha_iso(p['fecha']) != p['fecha_iso'] or not inicio <= p['fecha_iso'] < fin or p['fecha_iso'] > hoy
                    or any(type(p[k]) is not int or not 0 <= p[k] <= 999 for k in ('marcador_local','marcador_visitante'))):
                raise ValueError('El resultado no cumple las condiciones de cierre, fecha o procedencia.')
            if p['origen_marcador'] == 'fab':
                url = p['url_marcador'] or ''
                url_oficial(url, 'resultados-club' if '/resultados-club-' in url else 'delegacion-competicion')
            resultados.append(fila)
    if not resultados:
        raise ValueError('La captura carece de resultados confirmados.')
    return grupos, identidad, resultados


def documento(temporada, fecha, resultados):
    return {'version': 1, 'temporada': temporada, 'actualizado': fecha, 'partidos': resultados}


def huellas(temporada, contenido):
    return {'version': 1, 'temporada': temporada,
            'sha256': {nombre: sha256(datos).hexdigest() for nombre, datos in contenido.items()}}


def leer_edicion(carpeta, base, temporada):
    contenido = {RESULTADOS: leer_limitado(carpeta / RESULTADOS, MAX_FEED),
                 SQLITE: leer_limitado(carpeta / SQLITE, MAX_BASE)}
    if json.loads(leer_limitado(carpeta / HUELLAS, 1024)) != huellas(temporada, contenido):
        raise ValueError('Las huellas de la edición no coinciden con los archivos publicados.')
    with gzip.GzipFile(fileobj=BytesIO(contenido[SQLITE])) as archivo:
        datos = archivo.read(MAX_BASE + 1)
    if len(datos) > MAX_BASE:
        raise ValueError('La base descomprimida supera el límite.')
    # Validar el esquema y la integridad al restaurar, igual que al publicar. Las huellas
    # verifican el transporte; los datos sólo se aceptan desde la rama publicada de confianza.
    comprimida = base.with_name('origen-descomprimido.sqlite')
    comprimida.write_bytes(datos)
    instantanea(comprimida, base, temporada)
    grupos, ids, resultados = inventario(base, temporada)
    feed = json.loads(contenido[RESULTADOS])
    fecha = feed.get('actualizado') if isinstance(feed, dict) else None
    if not isinstance(fecha, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', fecha):
        raise ValueError('La edición carece de una fecha de publicación UTC válida.')
    datetime.fromisoformat(fecha.replace('Z', '+00:00'))
    if contenido[RESULTADOS] != serializar(documento(temporada, fecha, resultados)):
        raise ValueError('Los resultados publicados y la base SQLite no coinciden.')
    return grupos, ids, resultados, fecha


def publicar(datos, base, temporada):
    carpeta = carpeta_temporada(datos, temporada)
    carpeta.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=carpeta.parent) as tmp:
        temporal = Path(tmp)
        limpio = temporal / 'limpia.sqlite'
        instantanea(base, limpio, temporada)
        grupos, ids, resultados = inventario(limpio, temporada)
        fecha = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        if carpeta.exists():
            previa = temporal / 'previa.sqlite'
            antiguos_grupos, antiguos_ids, anteriores, anterior = leer_edicion(carpeta, previa, temporada)
            if not antiguos_grupos.items() <= grupos.items() or not antiguos_ids.items() <= ids.items():
                raise ValueError('La captura pierde o sustituye identidades del calendario publicado.')
            por_id = {p['id']: p for p in resultados}
            if any(por_id.get(p['id']) != p for p in anteriores):
                raise ValueError('La captura elimina o modifica un marcador ya publicado.')
            if resultados == anteriores:
                fecha = anterior
                if leer_limitado(previa, MAX_BASE) == leer_limitado(limpio, MAX_BASE):
                    return len(resultados)
        feed = serializar(documento(temporada, fecha, resultados))
        if len(feed) > MAX_FEED:
            raise ValueError('El resumen de la web supera el límite de tamaño.')
        contenido = {RESULTADOS: feed, SQLITE: gzip.compress(leer_limitado(limpio, MAX_BASE), compresslevel=6, mtime=0)}
        contenido[HUELLAS] = serializar(huellas(temporada, contenido))
        edicion = temporal/'edicion'
        edicion.mkdir()
        for nombre, cuerpo in contenido.items():
            (edicion/nombre).write_bytes(cuerpo)
        if not carpeta.exists():
            edicion.rename(carpeta)
        else:
            # Estos archivos se publican juntos en un solo commit de la rama de datos.
            for nombre in contenido:
                (edicion/nombre).replace(carpeta/nombre)
    return len(resultados)


def restaurar(datos, base, temporada):
    carpeta = carpeta_temporada(datos, temporada)
    with archivo_nuevo(base) as temporal, TemporaryDirectory() as tmp:
        nueva = Path(tmp)/'restaurada.sqlite'
        _, _, resultados, _ = leer_edicion(carpeta, nueva, temporada)
        temporal.write_bytes(leer_limitado(nueva, MAX_BASE))
    return len(resultados)


def publicar_confirmados(datos, base, temporada):
    """Añade actas verificadas a partidos de la edición vigente tras una lectura parcial."""
    with TemporaryDirectory() as tmp:
        temporal = Path(tmp)
        anterior = temporal / 'anterior.sqlite'
        parcial = temporal / 'parcial.sqlite'
        restaurar(datos, anterior, temporada)
        instantanea(base, parcial, temporada)
        with closing(sqlite3.connect(anterior)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('ATTACH DATABASE ? AS parcial', (str(parcial),))
            filas = db.execute("""
                SELECT c.id,c.marcador_local,c.marcador_visitante,c.url_marcador,c.url,c.competicion,a.estado
                FROM main.partidos a JOIN parcial.partidos c
                    USING (id,group_id,match_key,fecha,fecha_iso,jornada,local,visitante,competicion,categoria,fase,grupo)
                WHERE a.es_resultado=0 AND c.origen_marcador='fab' AND c.estado='finalizado'
                  AND (a.url IS NULL OR a.url=c.url)
            """).fetchall()
            for fila in filas:
                if fila['estado'] not in ACTIVE_STATES:
                    continue
                fuente = fila['url_marcador'] or ''
                if '/resultados-club-' in fuente:
                    url_oficial(fuente, 'resultados-club')
                else:
                    oficial = url_oficial(fuente, 'delegacion-competicion')
                    if fila['url']:
                        coincide = oficial == fila['url']
                    else:
                        # Los grupos heredados de CENTRAL pueden carecer de la URL de competición.
                        coincide = slugify(unquote(oficial.rsplit('/', 1)[-1])) == slugify(fila['competicion'])
                    if not coincide:
                        raise ValueError('El marcador parcial no procede de la competición verificada.')
                # El escritor de la captura conserva origen FAB y estado finalizado para un
                # 0–0 únicamente cuando ha observado el cierre explícito en la fila oficial.
                db.execute("""UPDATE encuentros SET marcador_local=:marcador_local,marcador_visitante=:marcador_visitante,
                              estado='finalizado',origen_marcador='fab',url_marcador=:url_marcador WHERE id=:id""", dict(fila))
        # La edición propuesta sólo difiere en estos marcadores. Aplicar las mismas
        # comprobaciones de temporada, tanteos, integridad e histórico que en una pasada completa.
        return publicar(datos, anterior, temporada)


def _actas_de_grupo(db, grupo):
    """Compara el calendario íntegro antes de admitir un cierre con cambio de fecha."""
    anteriores = db.execute('SELECT * FROM main.encuentros WHERE group_id=? ORDER BY id', (grupo,)).fetchall()
    leidos = db.execute('SELECT * FROM parcial.encuentros WHERE group_id=? ORDER BY id', (grupo,)).fetchall()
    if not anteriores or len(anteriores) != len(leidos):
        raise ValueError('El grupo ha cambiado de tamaño.')
    identidad = ('id', 'match_key', 'ronda', 'jornada', 'equipo_local', 'equipo_visitante', 'local', 'visitante')
    cierres = []
    for anterior, fila in zip(anteriores, leidos, strict=True):
        if any(anterior[k] != fila[k] for k in identidad):
            raise ValueError('El grupo contiene un cambio de identidad.')
        if anterior['origen_marcador']:
            if any(anterior[k] != fila[k] for k in (
                    'fecha', 'fecha_iso', 'estado', 'origen_marcador', 'marcador_local', 'marcador_visitante')):
                raise ValueError('La captura contradice un marcador anterior.')
            continue
        if not fila['origen_marcador']:
            continue
        if (anterior['estado'] not in ACTIVE_STATES or fila['estado'] != 'finalizado'
                or fila['origen_marcador'] != 'fab'):
            raise ValueError('La captura incluye un cierre incompatible.')
        if any(anterior[k] != fila[k] for k in ('fecha', 'fecha_iso', 'hora', 'pabellon')):
            if fila['origen_horario'] != 'fab':
                raise ValueError('El horario modificado no tiene origen federativo.')
        cierres.append(fila)
    # Las fechas de los encuentros sin acta se conservan tal como estaban publicadas.
    cerrados = {f['id'] for f in cierres}
    cruces = {(p['fecha_iso'], p['equipo_local'], p['equipo_visitante'])
              for p in anteriores if p['fecha_iso'] and p['id'] not in cerrados}
    for fila in cierres:
        cruce = fila['fecha_iso'], fila['equipo_local'], fila['equipo_visitante']
        if cruce in cruces:
            raise ValueError('La fecha coincide con otra jornada de los mismos equipos.')
        cruces.add(cruce)
    return cierres


def publicar_verificados(datos, base, temporada):
    """Publica sólo actas cerradas de calendarios completos en una pasada limitada."""
    with TemporaryDirectory() as tmp:
        anterior, parcial = Path(tmp)/'anterior.sqlite', Path(tmp)/'parcial.sqlite'
        previos = restaurar(datos, anterior, temporada)
        instantanea(base, parcial, temporada)
        with closing(sqlite3.connect(anterior)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('ATTACH DATABASE ? AS parcial', (str(parcial),))
            grupos = db.execute("""
                SELECT DISTINCT g.id,g.url,g.competicion,a.url AS url_anterior
                FROM main.grupos a JOIN parcial.grupos g USING (id,clave,competicion,categoria,fase,grupo)
                JOIN parcial.encuentros c ON c.group_id=g.id
                JOIN main.encuentros p ON p.group_id=g.id AND p.id=c.id
                WHERE p.origen_marcador IS NULL AND c.origen_marcador='fab'
            """).fetchall()
            for grupo in grupos:
                url = url_oficial(grupo['url'] or '', 'delegacion-competicion')
                if grupo['url_anterior']:
                    coincide = url == grupo['url_anterior']
                else:
                    coincide = slugify(unquote(url.rsplit('/', 1)[-1])) == slugify(grupo['competicion'])
                if not coincide:
                    raise ValueError('La competición del grupo no coincide con la publicada.')
                for fila in _actas_de_grupo(db, grupo['id']):
                    if fila['url_marcador'] != url:
                        raise ValueError('Acta de otra competición.')
                    db.execute("""UPDATE encuentros SET marcador_local=:marcador_local,
                        marcador_visitante=:marcador_visitante, estado='finalizado', origen_marcador='fab',
                        url_marcador=:url_marcador, fecha=:fecha, fecha_iso=:fecha_iso, hora=:hora,
                        pabellon=:pabellon, origen_horario=:origen_horario WHERE id=:id""", dict(fila))
        total = publicar(datos, anterior, temporada)
        print(f'Actas nuevas verificadas en la lectura parcial: {total - previos}.')
        return total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operaciones = {'publicar': publicar, 'restaurar': restaurar, 'publicar-confirmados': publicar_confirmados,
                   'publicar-verificados': publicar_verificados}
    parser.add_argument('operacion', choices=operaciones)
    parser.add_argument('--datos', type=Path, required=True, help='raíz de la rama de datos')
    parser.add_argument('--temporada', required=True)
    parser.add_argument('--base', type=Path, required=True, help='captura SQLite local')
    args = parser.parse_args()
    try:
        total = operaciones[args.operacion](args.datos, args.base, args.temporada)
    except (OSError, EOFError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f'No se completó la edición provincial. {error}\n')
    print(f'{total} resultados verificados en la edición {args.temporada}.')


if __name__ == '__main__':
    main()
