"""Calendario provincial de una temporada en SQLite, independiente de CENTRAL."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote, unquote, urlsplit
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from scraper_common import fecha_iso, marcador_confirmado, slugify
from scripts.copia_publica import comprobar_copia


ESQUEMA = (
    "CREATE TABLE temporada (nombre TEXT PRIMARY KEY, huella_semilla TEXT) STRICT",
    """CREATE TABLE grupos (
        id TEXT PRIMARY KEY, clave TEXT NOT NULL UNIQUE, competicion TEXT NOT NULL,
        categoria TEXT NOT NULL, fase TEXT NOT NULL, grupo TEXT NOT NULL, url TEXT
    ) STRICT""",
    """CREATE TABLE encuentros (
        id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES grupos(id), match_key TEXT NOT NULL UNIQUE,
        ronda TEXT NOT NULL, equipo_local TEXT NOT NULL, equipo_visitante TEXT NOT NULL,
        jornada TEXT NOT NULL, fecha TEXT NOT NULL, fecha_iso TEXT NOT NULL, hora TEXT NOT NULL,
        local TEXT NOT NULL, visitante TEXT NOT NULL, pabellon TEXT NOT NULL, estado TEXT,
        marcador_local INTEGER, marcador_visitante INTEGER, origen_horario TEXT NOT NULL,
        origen_marcador TEXT, url_marcador TEXT,
        UNIQUE (group_id,ronda,equipo_local,equipo_visitante),
        CHECK ((marcador_local IS NULL) = (marcador_visitante IS NULL)),
        CHECK ((marcador_local IS NULL) = (origen_marcador IS NULL))
    ) STRICT""",
    """CREATE VIEW partidos AS SELECT e.id, e.match_key, e.group_id, t.nombre AS temporada,
        g.competicion, g.categoria, g.fase, g.grupo, g.url, e.jornada, e.fecha, e.fecha_iso,
        e.hora, e.local, e.visitante, e.marcador_local, e.marcador_visitante,
        e.origen_marcador IS NOT NULL AS es_resultado, e.estado, e.pabellon,
        e.origen_horario, e.origen_marcador, e.url_marcador
        FROM encuentros e JOIN grupos g ON g.id=e.group_id CROSS JOIN temporada t""",
)


def clave(*textos):
    partes = [slugify(t) for t in textos]
    if not all(partes):
        raise ValueError("Identidad incompleta en el calendario.")
    return json.dumps(partes, ensure_ascii=False, separators=(",", ":"))


def ronda(jornada):
    # La fecha prevista de la jornada puede cambiar en una lectura en vivo.
    # La captura archivada se coteja además con el rótulo completo y la fecha del partido.
    numero = re.fullmatch(r"jornada\s+(\d+)(?:\s*[-–]\s*(?:\d{1,2}/\d{1,2}/\d{4})?)?",
                          jornada.strip(), re.IGNORECASE)
    return "jornada-" + str(int(numero[1])) if numero else slugify(jornada)


def fechas_de_partido(p):
    fechas = re.findall(r"(?<!\d)\d{1,2}/\d{1,2}/\d{4}(?!\d)", p["jornada"])
    fecha = (p.get("fecha") or "").strip()
    if fecha:
        fechas.append(fecha)
    return fechas


def identidad(p):
    identificador = ronda(p["jornada"]), slugify(p["local"]), slugify(p["visitante"])
    if not all(identificador) or identificador[1] == identificador[2]:
        raise ValueError("Equipos o jornada ambiguos en el calendario.")
    return identificador


def texto_federativo(texto):
    return " ".join(texto.split()).casefold()


def identificador_nuevo(*partes):
    return str(uuid5(NAMESPACE_URL, json.dumps(partes, ensure_ascii=False)))


def url_oficial(url, pagina):
    forma = urlsplit(url)
    ruta = unquote(forma.path).rstrip("/")
    if (forma.scheme != "https" or forma.netloc != "www.andaluzabaloncesto.org" or
            forma.query or forma.fragment or
            not re.fullmatch(rf"/cadiz/{pagina}-\d+/[^/\\?#\x00-\x1f]+", ruta) or
            ruta.split("/")[-1].strip() in ("", ".", "..")):
        raise ValueError("La fuente no identifica una página oficial de Cádiz.")
    return f"https://{forma.netloc}{quote(ruta, safe='/-')}"


class AlmacenTemporada:
    def __init__(self, ruta, temporada, *, semilla=None):
        self.temporada = temporada
        m = re.fullmatch(r"(\d{4})-(\d{4})", temporada)
        if not m or int(m[2]) != int(m[1]) + 1:
            raise ValueError("La temporada debe indicar dos años consecutivos, p. ej. 2026-2027.")
        self.inicio, self.fin = f"{m[1]}-07-01", f"{m[2]}-07-01"
        self.incidencias = []
        ruta = Path(ruta)
        semilla = Path(semilla) if semilla is not None else None
        if semilla and (not semilla.is_file() or (ruta.exists() and ruta.samefile(semilla))):
            raise ValueError("La semilla debe ser una copia pública existente y distinta del destino.")
        huella = None
        if semilla:
            with semilla.open("rb") as archivo:
                huella = hashlib.file_digest(archivo, "sha256").hexdigest()
        self.db = sqlite3.connect(ruta, timeout=30)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA trusted_schema=OFF")
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                existe = self.db.execute("SELECT name FROM sqlite_schema WHERE name='temporada'").fetchone()
                if not existe:
                    if self.db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                        raise ValueError("El destino contiene otra base. Utiliza un archivo provincial separado.")
                    for sentencia in ESQUEMA:
                        self.db.execute(sentencia)
                    self.db.execute("INSERT INTO temporada VALUES (?,?)", (temporada, huella))
                    if semilla:
                        self._sembrar(semilla)
                ficha = self.db.execute("SELECT nombre,huella_semilla FROM temporada").fetchall()
                if len(ficha) != 1 or ficha[0]["nombre"] != temporada:
                    raise ValueError("La base provincial corresponde a otra temporada.")
                self.con_semilla = ficha[0]["huella_semilla"] is not None
                if huella and huella != ficha[0]["huella_semilla"]:
                    raise ValueError("La base provincial ya existe con otro origen.")
        except Exception:
            self.cerrar()
            raise

    def cerrar(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.cerrar()

    def _sembrar(self, ruta):
        uri = ruta.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as fuente:
            fuente.row_factory = sqlite3.Row
            fuente.execute("PRAGMA trusted_schema=OFF")
            fuente.execute("BEGIN")
            comprobar_copia(fuente)
            if fuente.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("La copia pública contiene referencias inválidas.")
            jerarquia = """FROM comp_groups g JOIN comp_categories ca ON g.category_id=ca.id
                           JOIN competitions co ON ca.competition_id=co.id WHERE co.season=?"""
            grupos = fuente.execute("SELECT g.id,co.name,ca.name,g.phase,g.name " + jerarquia,
                                    (self.temporada,)).fetchall()
            if not grupos:
                raise ValueError("La semilla no contiene grupos de la temporada solicitada.")
            for id_grupo, comp, cat, fase, grupo in grupos:
                self.db.execute("INSERT INTO grupos VALUES (?,?,?,?,?,?,NULL)",
                                (id_grupo, clave(comp, cat, fase, grupo), comp, cat, fase, grupo))

            consulta = """SELECT m.* FROM matches m WHERE m.group_id IN (SELECT g.id """ + jerarquia + ")"
            for p in fuente.execute(consulta, (self.temporada,)):
                if not p["match_key"] or p["es_resultado"] not in (0, 1):
                    raise ValueError("Partido incompleto en la semilla pública.")
                if p["fecha"] and not self.inicio <= fecha_iso(p["fecha"]) < self.fin:
                    raise ValueError("La fecha de un partido de la semilla no corresponde a la temporada.")
                puntos = p["marcador_local"], p["marcador_visitante"]
                if p["es_resultado"]:
                    if not all(type(v) is int and 0 <= v <= 999 for v in puntos):
                        raise ValueError("Resultado incoherente en la semilla.")
                elif puntos != (None, None):
                    raise ValueError("El tanteo de la semilla no concuerda con su estado.")
                self._insertar(p, p["id"], p["group_id"], p["match_key"], p["estado"],
                               "central", "central" if p["es_resultado"] else None, None)

    def _insertar(self, p, id_partido, id_grupo, match_key, estado, horario, origen, url):
        self.db.execute("""INSERT INTO encuentros (id,group_id,match_key,ronda,equipo_local,equipo_visitante,
            jornada,fecha,fecha_iso,hora,local,visitante,pabellon,estado,marcador_local,marcador_visitante,
            origen_horario,origen_marcador,url_marcador) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (id_partido, id_grupo, match_key, *identidad(p), p["jornada"], p["fecha"] or "",
             fecha_iso(p["fecha"] or ""), p["hora"] or "", p["local"], p["visitante"], p["pabellon"] or "",
             estado, p["marcador_local"] if origen else None, p["marcador_visitante"] if origen else None,
             horario, origen, url if origen else None))

    def _validar(self, partidos):
        filas = {}
        fechas_en_grupo = False
        enfrentamientos = set()
        hoy = datetime.now(ZoneInfo("Europe/Madrid")).date().isoformat()
        for p in partidos:
            if "DESCANSA" in p["local"].upper() or "DESCANSA" in p["visitante"].upper():
                continue
            fecha = (p.get("fecha") or "").strip()
            for dia in fechas_de_partido(p):
                if not self.inicio <= fecha_iso(dia) < self.fin:
                    raise ValueError(f"Fecha inválida o fuera de {self.temporada}: {dia}.")
                fechas_en_grupo = True
            ml, mv = p.get("marcador_local"), p.get("marcador_visitante")
            if (ml is None) != (mv is None) or any(
                n is not None and (type(n) is not int or not 0 <= n <= 999) for n in (ml, mv)
            ) or (p.get("es_resultado") and ml is None):
                raise ValueError("Fila de calendario con tanteo incompleto o ilegible.")
            if marcador_confirmado(p) and (not fecha or fecha_iso(fecha) > hoy):
                raise ValueError("El marcador carece de una fecha de partido ya alcanzada.")
            ident = identidad(p)
            if ident in filas:
                raise ValueError("El calendario repite un cruce en la misma jornada.")
            if fecha:
                cruce = (fecha_iso(fecha), *ident[1:])
                if cruce in enfrentamientos:
                    raise ValueError("Los mismos equipos figuran en dos jornadas con la misma fecha.")
                enfrentamientos.add(cruce)
            filas[ident] = dict(p, fecha=fecha, hora=p.get("hora") or "", pabellon=p.get("pabellon") or "")
        if not filas or not fechas_en_grupo:
            raise ValueError("No hay partidos con los que verificar la temporada del grupo.")
        return filas

    def guardar_grupo(self, partidos, categoria, grupo, fase, competicion, url, *, archivo=False, url_documento=None,
                      exigir_completo=False):
        self.incidencias = []
        url = url_oficial(url, "delegacion-competicion")
        fuente = url
        if url_documento is not None:
            if "/resultados-club-" in urlsplit(url_documento).path:
                fuente = url_oficial(url_documento, "resultados-club")
            elif url_oficial(url_documento, "delegacion-competicion") != url:
                raise ValueError("La fuente del marcador pertenece a otra competición.")
        nombre = clave(competicion, categoria, fase, grupo)
        filas = self._validar(partidos)
        archivo_sobre_semilla = archivo and self.con_semilla
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            g = self.db.execute("SELECT id,url FROM grupos WHERE clave=?", (nombre,)).fetchone()
            if g is None and archivo_sobre_semilla:
                self.incidencias.append("Grupo archivado sin correspondencia en CENTRAL.")
                return False
            cambios = False
            if g is None:
                id_grupo = identificador_nuevo(self.temporada, nombre)
                self.db.execute("INSERT INTO grupos VALUES (?,?,?,?,?,?,?)",
                    (id_grupo, nombre, competicion, categoria, fase, grupo, url))
                cambios = True
            else:
                id_grupo = g["id"]
                if g["url"] and g["url"] != url:
                    raise ValueError("Hay dos URLs federativas para el mismo grupo.")
                if not g["url"] and not archivo_sobre_semilla:
                    self.db.execute("UPDATE grupos SET url=? WHERE id=?", (url, id_grupo))
                    cambios = True
            existentes = self.db.execute("SELECT * FROM encuentros WHERE group_id=?", (id_grupo,)).fetchall()
            por_identidad = {(p["ronda"], p["equipo_local"], p["equipo_visitante"]): p for p in existentes}
            if not archivo:
                ausentes = len(por_identidad.keys() - filas.keys())
                if ausentes:
                    self.incidencias.append(f"El calendario leído omite {ausentes} de los partidos guardados.")
                if exigir_completo and filas.keys() - por_identidad.keys() and g is not None:
                    self.incidencias.append("El calendario contiene cruces que no figuran en la copia.")
            # Una fila con la misma fecha y equipos pero con otra jornada necesita revisión.
            por_fecha = {(p["fecha_iso"], p["equipo_local"], p["equipo_visitante"]): p["id"]
                         for p in existentes if p["fecha_iso"]}
            for ident, p in filas.items():
                anterior = por_identidad.get(ident)
                dia = fecha_iso(p["fecha"])
                etiqueta = f"{p['local']} – {p['visitante']} ({p['jornada']})"
                if anterior is None:
                    rival_invertido = por_identidad.get((ident[0], ident[2], ident[1]))
                    if (archivo_sobre_semilla or (dia, *ident[1:]) in por_fecha or
                            (rival_invertido is not None and dia == rival_invertido["fecha_iso"])):
                        self.incidencias.append(f"{etiqueta}: sin correspondencia inequívoca.")
                        continue
                    id_partido = identificador_nuevo(self.temporada, id_grupo, *ident)
                    key = f"{self.temporada}_{id_partido}"
                    final = marcador_confirmado(p)
                    self._insertar(p, id_partido, id_grupo, key, "finalizado" if final else "proximo",
                                   "fab", "fab" if final else None, fuente)
                    cambios = True
                    continue
                otros_equipos = any(texto_federativo(p[k]) != texto_federativo(anterior[k])
                                    for k in ("local", "visitante"))
                if otros_equipos or (archivo and (dia != anterior["fecha_iso"] or
                        texto_federativo(p["jornada"]) != texto_federativo(anterior["jornada"]))):
                    self.incidencias.append(f"{etiqueta}: la fecha, la jornada o los equipos difieren de la copia.")
                    continue
                otra_fila = por_fecha.get((dia, *ident[1:]))
                if otra_fila and otra_fila != anterior["id"]:
                    self.incidencias.append(f"{etiqueta}: la fecha corresponde a otra jornada de estos equipos.")
                    continue
                if anterior["origen_marcador"]:
                    if marcador_confirmado(p) and (anterior["marcador_local"], anterior["marcador_visitante"]) != (
                            p["marcador_local"], p["marcador_visitante"]):
                        self.incidencias.append(f"{etiqueta}: marcador distinto del acta conservada.")
                    continue
                if marcador_confirmado(p):
                    if anterior["estado"] in {"cancelado", "aplazado", "suspendido"}:
                        self.incidencias.append(f"{etiqueta}: estado previo incompatible con una confirmación.")
                        continue
                    self.db.execute("""UPDATE encuentros SET marcador_local=?,marcador_visitante=?,
                        estado='finalizado',origen_marcador='fab',url_marcador=? WHERE id=?""",
                        (p["marcador_local"], p["marcador_visitante"], fuente, anterior["id"]))
                    cambios = True
                horario = tuple(p[k] for k in ("jornada", "fecha", "hora", "pabellon"))
                if not archivo and horario != tuple(anterior[k] for k in ("jornada", "fecha", "hora", "pabellon")):
                    if not dia and anterior["fecha_iso"]:
                        self.incidencias.append(f"{etiqueta}: la nueva lectura ha omitido la fecha guardada.")
                        continue
                    self.db.execute("""UPDATE encuentros SET jornada=?,fecha=?,hora=?,pabellon=?,
                        fecha_iso=?,origen_horario='fab' WHERE id=?""", (*horario, dia, anterior["id"]))
                    cambios = True
            if exigir_completo and self.incidencias:
                # Salir de la transacción con una excepción revierte únicamente este grupo.
                raise ValueError(" / ".join(self.incidencias))
            return cambios
