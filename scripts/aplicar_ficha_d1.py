"""Publica marcadores de una ficha oficial en la base D1 deportiva de CENTRAL."""
import argparse
from datetime import date
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.request import Request, build_opener

RAIZ = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(RAIZ))

from copia_ficha_club import CopiaInvalida, MAX_BYTES_COPIA, leer_entrada, preparar_lote, temporada_partido
from marcadores_club import SinRedirecciones, extraer_ficha_club
from scraper_common import es_equipo_del_club, fecha_iso, slugify
from scraper_schedule import utc_now
from scripts.aplicar_ficha_sqlite import validar_marcadores

# La jerarquía importada no contiene slugs normalizados. Se resuelven los nombres
# con el mismo slugify del extractor, sin descargar el calendario de la temporada.
CATALOGO = """
    SELECT json_array('grupo', co.season, co.name, ca.name, g.phase, g.name, g.id, ca.id, co.id) AS fila
    FROM comp_groups g JOIN comp_categories ca ON ca.id=g.category_id
        JOIN competitions co ON co.id=ca.competition_id
    WHERE co.season IN (SELECT value FROM json_each(?1))
    UNION ALL
    SELECT json_array('alias', c.id, a.id, a.team_name, a.is_primary, a.priority) AS fila
    FROM clubs c JOIN club_team_aliases a ON a.club_id=c.id WHERE c.slug=?2
"""

CAMPOS_PARTIDO = (
    "id", "group_id", "fecha", "hora", "jornada", "local", "visitante", "match_key",
    "marcador_local", "marcador_visitante", "es_resultado", "estado",
)

def consulta_partidos(parametro):
    columnas = ", ".join("m." + nombre for nombre in CAMPOS_PARTIDO)
    return f"""
        SELECT json_array('partido', {columnas}) AS fila
        FROM json_each({parametro}) f JOIN matches m
          ON m.group_id=json_extract(f.value,'$[0]') AND m.fecha=json_extract(f.value,'$[1]')
    """


# Comprobar ambos sentidos detecta altas y bajas y no sólo ediciones por ID.
# MATERIALIZED fija la comparación antes de modificar la primera fila del UPDATE.
COMPROBAR = f"""
    WITH actuales(fila) AS MATERIALIZED ({CATALOGO} UNION ALL {consulta_partidos('?3')}),
    anteriores(fila) AS MATERIALIZED (SELECT value FROM json_each(?4)),
    vigente(ok) AS MATERIALIZED (
        SELECT NOT EXISTS (SELECT fila FROM actuales EXCEPT SELECT fila FROM anteriores)
           AND NOT EXISTS (SELECT fila FROM anteriores EXCEPT SELECT fila FROM actuales)
    )
"""
ACTUALIZAR = COMPROBAR + """
    UPDATE matches SET marcador_local=json_extract(n.value,'$[1]'),
        marcador_visitante=json_extract(n.value,'$[2]'), es_resultado=1, estado='finalizado'
    FROM json_each(?5) n
    WHERE matches.id=json_extract(n.value,'$[0]') AND (SELECT ok FROM vigente)
    RETURNING id
"""


def json_compacto(valor):
    return json.dumps(valor, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def fechas_por_grupo(html, config):
    if not isinstance(html, str) or not html.strip() or len(html.encode("utf-8")) > MAX_BYTES_COPIA:
        raise CopiaInvalida("Falta el fragmento HTML o supera los 40.000 bytes.")
    try:
        grupos = extraer_ficha_club(html, config["team_name"], copia_manual=True)
    except Exception:
        raise CopiaInvalida("La copia no identifica una ficha y un calendario válidos.") from None
    fechas = {}
    for (_, *contexto), filas in grupos.items():
        for fila in filas:
            if fila["es_resultado"]:
                iso = fecha_iso(fila["fecha"])
                if not iso:
                    raise CopiaInvalida("La ficha no identifica la fecha de un resultado.")
                temporada = temporada_partido(fila["fecha"], config["season"])
                # CENTRAL admite D/M y DD/MM e históricamente conserva el texto de la FAB.
                dia = date.fromisoformat(iso)
                variantes = {f"{d}/{m}/{dia.year:04d}" for d in (dia.day, f"{dia.day:02d}")
                             for m in (dia.month, f"{dia.month:02d}")}
                fechas.setdefault((temporada, *contexto), set()).update(variantes)
    if not fechas:
        raise CopiaInvalida("El fragmento no contiene marcadores para comprobar.")
    return fechas


def aplicar(consulta, html, config, *, ahora=None, solo_comprobar=False, exigir_coincidencias=False):
    """consulta(sql, params) ejecuta una sentencia D1 y devuelve sus filas como diccionarios."""
    fechas = fechas_por_grupo(html, config)
    temporadas = sorted({contexto[0] for contexto in fechas})
    parametros = [json_compacto(temporadas), config["team_slug"]]
    catalogo = [r["fila"] for r in consulta(CATALOGO, parametros)]
    aliases, contextos, pares = set(), {}, []
    grupos_por_contexto = {}
    for documento in catalogo:
        tipo, *fila = json.loads(documento)
        if tipo == "alias":
            aliases.add(fila[2])
        elif tipo == "grupo":
            temporada, competicion, categoria, fase, grupo, id_grupo, _, _ = fila
            contexto = (temporada, *map(slugify, (competicion, categoria, fase, grupo)))
            if contexto in fechas:
                if contexto in grupos_por_contexto:
                    raise CopiaInvalida("Varios grupos de D1 tienen el mismo contexto federativo.")
                grupos_por_contexto[contexto] = id_grupo
                contextos[id_grupo] = dict(temporada=temporada, competicion=competicion,
                                           categoria=categoria, fase=fase, grupo=grupo)
                pares.extend((id_grupo, dia) for dia in sorted(fechas[contexto]))
    if not aliases:
        raise CopiaInvalida("El club configurado no tiene equipos inscritos en D1.")

    grupos_y_fechas = json_compacto(sorted(pares))
    filas = [r["fila"] for r in consulta(consulta_partidos("?1"), [grupos_y_fechas])] if pares else []
    partidos = {}
    for documento in filas:
        fila = dict(zip(CAMPOS_PARTIDO, json.loads(documento)[1:], strict=True))
        equipos = (fila["local"], fila["visitante"])
        if any(es_equipo_del_club(e, config["team_name"]) for e in equipos):
            partidos[fila["id"]] = dict(fila, **contextos[fila["group_id"]], inscrito=bool(aliases.intersection(equipos)))
    lote, ausentes = preparar_lote(html, partidos.values(), config, incluir_cierre=True)
    if exigir_coincidencias and ausentes:
        raise CopiaInvalida("Uno o más resultados oficiales no tienen un partido correspondiente en D1.")
    nuevos, repetidos = validar_marcadores(lote, partidos, ahora or utc_now())
    omitidos = ausentes + repetidos
    if not lote:
        return 0, omitidos

    parametros.extend([grupos_y_fechas, json_compacto(catalogo + filas)])
    if solo_comprobar or not nuevos:
        if consulta(COMPROBAR + "SELECT ok FROM vigente", parametros) != [{"ok": 1}]:
            raise CopiaInvalida("La identidad o el estado de los partidos cambió durante la comprobación.")
        return len(nuevos), omitidos

    cambios = {p["id"]: [p["marcador_local"], p["marcador_visitante"]] for p in nuevos}
    objetivos = json_compacto([[id_, *marcador] for id_, marcador in cambios.items()])
    escritos = consulta(ACTUALIZAR, [*parametros, objetivos])
    if len(escritos) == len(cambios) and {r["id"] for r in escritos} == set(cambios):
        return len(nuevos), omitidos
    if escritos:
        raise CopiaInvalida("D1 no confirmó los identificadores del lote completo.")

    # Otro escritor pudo entregar exactamente los mismos resultados. Sólo se
    # admite si coincide la instantánea final completa, incluidos grupos y alias.
    esperadas = []
    for documento in filas:
        fila = json.loads(documento)
        if fila[1] in cambios:
            fila[-4:] = [*cambios[fila[1]], 1, "finalizado"]
            documento = json_compacto(fila)
        esperadas.append(documento)
    parametros[-1] = json_compacto(catalogo + esperadas)
    if consulta(COMPROBAR + "SELECT ok FROM vigente", parametros) == [{"ok": 1}]:
        return 0, omitidos + len(nuevos)
    raise CopiaInvalida("Cambió el calendario o la inscripción durante la entrega a D1. Revisa el lote.")


class ErrorD1(RuntimeError):
    """Diagnóstico público sin contenido de las consultas o credenciales."""


class ClienteD1:
    def __init__(self, cuenta, base, token):
        if not isinstance(cuenta, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", cuenta):
            raise ErrorD1("FAB_D1_ACCOUNT_ID debe ser un identificador de cuenta válido.")
        if not isinstance(base, str) or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", base):
            raise ErrorD1("FAB_D1_DATABASE_ID debe ser el UUID de la base D1.")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ErrorD1("Falta un FAB_D1_API_TOKEN válido.")
        self.url = f"https://api.cloudflare.com/client/v4/accounts/{cuenta}/d1/database/{base}/query"
        self.token = token
        self.cliente = build_opener(SinRedirecciones())

    def consulta(self, sql, params):
        cuerpo = json.dumps({"sql": sql, "params": params}, ensure_ascii=False, allow_nan=False).encode("utf-8")
        peticion = Request(self.url, method="POST", data=cuerpo, headers={"Content-Type": "application/json"})
        peticion.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with self.cliente.open(peticion, timeout=30) as respuesta:
                if not 200 <= respuesta.status < 300:
                    raise ErrorD1(f"D1 respondió HTTP {respuesta.status}.")
                datos = json.load(respuesta)
        except HTTPError as error:
            error.close()
            raise ErrorD1(f"D1 respondió HTTP {error.code}.") from None
        except (OSError, HTTPException, ValueError):
            raise ErrorD1("No se pudo confirmar la respuesta de D1.") from None

        if not isinstance(datos, dict) or datos.get("success") is not True or datos.get("errors"):
            raise ErrorD1("La API de Cloudflare no confirmó la consulta D1.")
        resultados = datos.get("result")
        if not isinstance(resultados, list) or len(resultados) != 1:
            raise ErrorD1("Se esperaba un único resultado D1.")
        resultado = resultados[0]
        if not isinstance(resultado, dict) or resultado.get("success") is not True or resultado.get("error"):
            raise ErrorD1("D1 no confirmó la ejecución de la sentencia.")
        filas = resultado.get("results")
        if not isinstance(filas, list) or not all(isinstance(fila, dict) for fila in filas):
            raise ErrorD1("D1 no devolvió una lista de filas válida.")
        return filas


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    entrada = parser.add_mutually_exclusive_group(required=True)
    entrada.add_argument("fragmento", type=Path, nargs="?", help="HTML de scripts/preparar_ficha_club.py")
    entrada.add_argument("--evento", action="store_true", help="leer la copia de un workflow_dispatch de main")
    parser.add_argument("--solo-comprobar", action="store_true", help="validar el lote en D1 sin escribir")
    parser.add_argument("--exigir-coincidencias", action="store_true", help="rechazar un resultado sin partido en D1")
    args = parser.parse_args()
    try:
        if args.evento:
            html = leer_entrada()
        else:
            with args.fragmento.open("rb") as archivo:
                datos = archivo.read(MAX_BYTES_COPIA + 1)
            if len(datos) > MAX_BYTES_COPIA:
                raise CopiaInvalida("El fragmento supera los 40.000 bytes.")
            html = datos.decode("utf-8")
        config = json.loads((RAIZ / "team_config.json").read_text(encoding="utf-8"))
        cliente = ClienteD1(os.environ.get("FAB_D1_ACCOUNT_ID"), os.environ.get("FAB_D1_DATABASE_ID"),
                            os.environ.get("FAB_D1_API_TOKEN"))
        nuevos, omitidos = aplicar(cliente.consulta, html, config, solo_comprobar=args.solo_comprobar,
                                   exigir_coincidencias=args.exigir_coincidencias)
    except (CopiaInvalida, ErrorD1) as error:
        parser.exit(1, f"No se ha confirmado el lote en D1. {error}\n")
    except (OSError, ValueError, KeyError):
        parser.exit(1, "No se pudo leer el fragmento o la respuesta de D1.\n")
    estado = "por confirmar" if args.solo_comprobar else "confirmados"
    print(f"D1: {nuevos} marcadores {estado}, {omitidos} sin cambios.")


if __name__ == "__main__":
    main()
