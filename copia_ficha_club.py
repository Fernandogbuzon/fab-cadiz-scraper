"""Publica en CLUB marcadores pendientes desde un fragmento guardado por el mantenedor."""
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

from marcadores_club import api_club, clave_partido, extraer_ficha_club, jornada_compatible
from scraper_common import es_equipo_del_club, fecha_iso, slugify

MAX_BYTES_COPIA = 40_000


class CopiaInvalida(ValueError):
    """Mensaje que se puede mostrar sin exponer texto del fragmento."""


def leer_entrada():
    # El runner imprime los env explícitos de cada step. El HTML se lee del
    # evento que GitHub ya entrega y su contenido nunca pasa por el shell.
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch" or os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise CopiaInvalida("La copia manual sólo se acepta en un despacho manual de main.")
    evento = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    return (evento.get("inputs") or {}).get("ficha_html")


def preparar_lote(html, partidos, config):
    if not isinstance(html, str) or not html.strip() or len(html.encode("utf-8")) > MAX_BYTES_COPIA:
        raise CopiaInvalida("Falta el fragmento HTML o supera los 40.000 bytes.")
    ficha = config["club_results_url"]
    if not re.fullmatch(r"https://www\.andaluzabaloncesto\.org/cadiz/resultados-club-[0-9]+/[\w%-]+", ficha):
        raise CopiaInvalida("URL oficial del club no válida en la configuración.")
    try:
        grupos = extraer_ficha_club(html, config["team_name"], copia_manual=True)
    except Exception:
        # lxml y los diagnósticos del extractor pueden contener texto del fragmento.
        raise CopiaInvalida("La copia no identifica una ficha y un calendario válidos.") from None

    competiciones = defaultdict(set)
    for url in config["competitions"]:
        forma = urlsplit(url)
        ruta = re.fullmatch(r"/cadiz/delegacion-competicion-([0-9]+)/([^/]+)", forma.path)
        if forma.scheme == "https" and forma.netloc == "www.andaluzabaloncesto.org" and not forma.query and not forma.fragment and ruta:
            competiciones[slugify(unquote(ruta[2]))].add(ruta[1])
    candidatos = defaultdict(lambda: defaultdict(list))
    for partido in partidos:
        temporada = config["season"]
        if temporada == "auto":
            fecha = fecha_iso(partido["fecha"])
            if not fecha:
                continue
            inicio = int(fecha[:4]) - (int(fecha[5:7]) < 7)
            temporada = f"{inicio}-{inicio + 1}"
        if partido["temporada"] == temporada and any(
            es_equipo_del_club(partido[lado], config["team_name"]) for lado in ("local", "visitante")
        ):
            contexto = tuple(slugify(partido[k]) for k in ("competicion", "categoria", "fase", "grupo"))
            candidatos[contexto][clave_partido(partido)].append(partido)

    lote = []
    omitidos = 0
    for (id_comp, competicion, categoria, fase, grupo), filas in grupos.items():
        por_partido = candidatos[competicion, categoria, fase, grupo]
        if len({p["group_id"] for partidos_grupo in por_partido.values() for p in partidos_grupo}) > 1:
            raise CopiaInvalida("Varios grupos de CLUB tienen el mismo contexto federativo.")
        identidades = set()
        for fila in filas:
            clave = clave_partido(fila)
            if not all(clave) or clave in identidades:
                raise CopiaInvalida("El fragmento contiene un partido incompleto o repetido.")
            identidades.add(clave)
            if not fila["es_resultado"]:
                continue
            opciones = por_partido.get(clave)
            if not opciones:
                omitidos += 1
                continue
            if competiciones[competicion] != {id_comp}:
                raise CopiaInvalida("La competición de la copia no está identificada en la configuración.")
            if (not fila["jornada"] or (fila["marcador_local"] == fila["marcador_visitante"] == 0
                                        and not fila.get("finalizado_explicito"))):
                raise CopiaInvalida("El fragmento contiene un marcador sin confirmación suficiente.")
            if len(opciones) != 1 or not opciones[0].get("jornada") or not jornada_compatible(opciones[0], fila):
                raise CopiaInvalida("La identidad o la jornada no coinciden de forma única con CLUB.")
            partido = opciones[0]
            resultado = {k: partido[k] for k in ("id", "group_id", "fecha", "local", "visitante")}
            resultado.update(marcador_local=fila["marcador_local"], marcador_visitante=fila["marcador_visitante"], fuente=ficha)
            lote.append(resultado)
    if not lote and not omitidos:
        raise CopiaInvalida("El fragmento no contiene marcadores para comprobar.")
    if len(lote) > 64 or len({p["id"] for p in lote}) != len(lote):
        raise CopiaInvalida("El lote supera 64 pendientes o contiene identificadores repetidos.")
    return lote, omitidos


def main():
    html = leer_entrada()
    config = json.loads(Path(__file__).with_name("team_config.json").read_text(encoding="utf-8"))
    partidos = api_club().get("partidos")
    if not isinstance(partidos, list):
        raise RuntimeError("CLUB no ha devuelto su lista de pendientes.")
    lote, omitidos = preparar_lote(html, partidos, config)
    if lote:
        # La RPC vuelve a verificar las identidades y confirma todo en una transacción.
        confirmados = api_club({"resultados": lote}).get("guardados")
        if type(confirmados) is not int or confirmados != len(lote):
            raise RuntimeError("CLUB no ha confirmado el lote.")
    print(f"Copia manual de la ficha oficial {config['club_results_url']}: "
          f"{len(lote)} marcadores confirmados en CLUB, {omitidos} sin pendiente coincidente.")


if __name__ == "__main__":
    try:
        main()
    except CopiaInvalida as error:
        # Sólo los errores de validación propios contienen texto apto para los logs.
        sys.exit(f"No se pudo validar la copia manual: {error}")
    except Exception:
        sys.exit("No se pudo completar la comprobación o la entrega a CLUB.")
