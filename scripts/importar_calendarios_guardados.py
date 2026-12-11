"""Contrasta en SQLite todos los equipos de los calendarios FAB guardados por el operador."""
import argparse
import asyncio
from collections import defaultdict
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote, unquote, urlsplit

from lxml import html

RAIZ = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(RAIZ))

from scraper_common import competition_storage_slug, extraer_partidos_pagina, fecha_iso, slugify
from scripts.temporada_provincial import AlmacenTemporada, ronda

ORIGEN = "https://www.andaluzabaloncesto.org"
PROVINCIA = "Delegación de Cádiz"
RUTA_COMPETICION = re.compile(r"/cadiz/delegacion-competicion-([0-9]+)/([^/?#]+)")
MAX_BYTES = 32 * 1024 * 1024


def texto(nodo):
    return " ".join(nodo.text_content().split())


def unico(nodos, etiqueta):
    if len(nodos) != 1:
        raise ValueError(f"{etiqueta} ausente o ambiguo.")
    return nodos[0]


def catalogo(documento):
    indice = {}
    for enlace in documento.xpath('//a[starts-with(@href,"/cadiz/delegacion-competicion-")]'):
        ruta = enlace.get("href")
        forma = RUTA_COMPETICION.fullmatch(ruta)
        if not forma or not texto(enlace):
            continue
        identidad = (texto(enlace), ORIGEN + quote(unquote(ruta), safe="/-"))
        anterior = indice.setdefault(forma[1], identidad)
        if identidad != anterior:
            raise ValueError("El índice de la FAB asigna varias identidades a la misma competición.")
    return indice


def seleccion(documento, campo):
    controles = [s for s in documento.xpath("//select[@name]") if s.get("name").split("$")[-1] == campo]
    op = unico(unico(controles, campo).xpath('option[@value!="" and @selected]'), campo)
    if not texto(op):
        raise ValueError(f"{campo} vacío.")
    return texto(op)


def calendarios(documento, url_ficha):
    titulo = texto(unico(documento.xpath("//head/title"), "Título"))
    app = documento.xpath('//meta[@name="application-name"]/@content')
    if app != ["Federación Andaluza de Baloncesto"] or not titulo.endswith(" - " + PROVINCIA):
        raise ValueError("El documento no identifica una página de la FAB en Cádiz.")
    formulario = unico(documento.xpath('//form[@id="aspnetForm"]'), "Formulario de la FAB")
    accion = unquote(formulario.get("action", ""))
    indice = catalogo(documento)
    panel = unico(formulario.xpath('.//*[@id="calendario" or @id="calendarios"]'), "Calendario")
    if panel.get("id") == "calendario":
        comp, url = unico([c for c in indice.values() if accion == "./" + unquote(c[1].split("/")[-1])], "Competición")
        cat, fase, grupo = (seleccion(formulario, k) for k in ("DDLCategorias", "DDLFases", "DDLGrupos"))
        if titulo != " - ".join((comp, cat, fase, grupo, PROVINCIA)):
            raise ValueError("El título de la FAB no coincide con los filtros de competición, categoría, fase y grupo.")
        return url, [(comp, cat, fase, grupo, url, panel)]

    club = texto(unico(formulario.xpath('.//article[contains(concat(" ",normalize-space(@class)," ")," tarjetas_equipos ")]/header/h5'), "Club"))
    ruta = urlsplit(url_ficha)
    if (ruta.scheme != "https" or ruta.netloc != "www.andaluzabaloncesto.org" or ruta.query or ruta.fragment
            or not re.fullmatch(r"/cadiz/resultados-club-[0-9]+/[^/]+", ruta.path)
            or accion != "./" + unquote(ruta.path.split("/")[-1])
            or titulo != f"Resultados {club} - Federación Andaluza de Baloncesto - {PROVINCIA}"):
        raise ValueError("La ficha del club no coincide con el origen indicado.")
    grupos = []
    ids = panel.xpath(".//*[@id]/@id")
    if len(ids) != len(set(ids)):
        raise ValueError("Identificadores de calendario duplicados en la ficha.")
    for cab in panel.xpath('.//header[starts-with(@id,"pestana_competicion_calendario_")]'):
        id_comp = cab.get("id").removeprefix("pestana_competicion_calendario_")
        comp, url = indice.get(id_comp, ("", ""))
        if not comp or comp != texto(unico(cab.xpath("h4"), "Competición de la ficha")):
            raise ValueError("Competición de la ficha incoherente con el índice de Cádiz.")
        seccion = unico(panel.xpath('.//div[@id=$id]', id="capa_competicion_calendario_" + id_comp), "Panel de competición")
        for encabezado in seccion.xpath('./header[starts-with(@id,"pestana_calendario_")]'):
            etiquetas = texto(unico(encabezado.xpath("h4"), "Grupo")).split(" - ")
            if len(etiquetas) != 3 or not all(etiquetas):
                raise ValueError("El grupo de la ficha no identifica categoría, fase y grupo separadamente.")
            id_grupo = encabezado.get("id").replace("pestana_", "capa_", 1)
            cuerpo = unico(seccion.xpath('./div[@id=$id]', id=id_grupo), "Panel de grupo")
            grupos.append((comp, *etiquetas, url, cuerpo))
    identidades = [tuple(map(slugify, g[:4])) for g in grupos]
    if (not grupos or len(set(identidades)) != len(grupos)
            or sum(len(g[-1].xpath(".//tr[td]")) for g in grupos) != len(panel.xpath(".//tr[td]"))):
        raise ValueError("La ficha contiene grupos ambiguos o filas fuera de los calendarios identificados.")
    return url_ficha, grupos


def documento_inerte(panel):
    """Sólo copiamos los elementos y atributos deportivos a un DOM separado del navegador."""
    contenidos = html.Element("div", id="calendario")
    etiquetas = {"header", "div", "h4", "h5", "table", "thead", "tbody", "tr", "td", "th", "strong", "br"}
    descartar = {"script", "style", "template", "iframe", "object", "svg", "math", "noscript"}

    def copiar(original):
        if not isinstance(original.tag, str) or original.tag in descartar:
            return None
        nuevo = html.Element(original.tag if original.tag in etiquetas else "span")
        for k in ("class", "data-estado", "aria-label", "title"):
            if k in original.attrib:
                nuevo.set(k, original.get(k))
        nuevo.text = original.text
        for elemento in original:
            hijo = copiar(elemento)
            if hijo is not None:
                hijo.tail = elemento.tail
                nuevo.append(hijo)
        return nuevo

    for hijo in panel:
        fragmento = copiar(hijo)
        if fragmento is None:
            continue
        if hijo.tag == "table":
            # En la ficha los calendarios de cada grupo tienen la tabla como hermano directo.
            envoltorio = html.Element("div", {"class": "table-responsive"})
            envoltorio.append(fragmento)
            fragmento = envoltorio
        contenidos.append(fragmento)
    return html.tostring(contenidos, encoding="unicode")


async def leer_archivo(pagina, archivo, temporada, url_ficha):
    with archivo.open("rb") as lector:
        datos = lector.read(MAX_BYTES + 1)
    if len(datos) > MAX_BYTES or not re.search(rb"</html>\s*$", datos, re.IGNORECASE):
        raise ValueError("El archivo excede 32 MiB o no conserva el final del documento HTML.")
    doc = html.fromstring(datos.decode("utf-8-sig"), parser=html.HTMLParser(no_network=True))
    origen, grupos = calendarios(doc, url_ficha)
    informe = {"archivo": archivo.name, "sha256": hashlib.sha256(datos).hexdigest(), "origen": origen, "grupos": []}
    lecturas = []
    inicio, fin = (date(int(a), 7, 1).isoformat() for a in temporada.split("-"))
    for comp, cat, fase, grupo, url, panel in grupos:
        partidos = await extraer_partidos_pagina(pagina, calendario_guardado=documento_inerte(panel))
        if not partidos or len(partidos) != len(panel.xpath(".//tr[td]")):
            raise ValueError(f"El calendario de {cat} / {fase} / {grupo} contiene tablas vacías o ilegibles.")
        fechas = [fecha_iso(p["fecha"]) for p in partidos if p["fecha"]]
        if not fechas or any(not inicio <= f < fin for f in fechas):
            raise ValueError(f"El calendario de {cat} / {grupo} incluye fechas ajenas a {temporada} o ilegibles.")
        info = dict(competicion=comp, categoria=cat, fase=fase, grupo=grupo, url=url, partidos=len(partidos),
                    resultados=sum(p["es_resultado"] for p in partidos), origen_documento=origen)
        informe["grupos"].append(info)
        lecturas.append((info, partidos))
    return informe, lecturas


def identidad(info, partido):
    # La hora o una corrección de fecha no convierten un acta de la misma jornada en otro partido.
    contexto = tuple(slugify(info[k]) for k in ("competicion", "categoria", "fase", "grupo"))
    return (*contexto, ronda(partido["jornada"]), *sorted(slugify(partido[k]) for k in ("local", "visitante")))


def cotejar(lecturas):
    tanteos = defaultdict(set)
    for info, partidos in lecturas:
        for p in partidos:
            if p["es_resultado"]:
                tanteos[identidad(info, p)].add((slugify(p["local"]), p["marcador_local"], p["marcador_visitante"]))
    conflictos = {clave for clave, valores in tanteos.items() if len(valores) > 1}
    for info, partidos in lecturas:
        dudosos = []
        for p in partidos:
            if p["es_resultado"] and identidad(info, p) in conflictos:
                dudosos.append({k: p[k] for k in ("jornada", "local", "visitante", "marcador_local", "marcador_visitante")})
                p.update(es_resultado=False, marcador_local=None, marcador_visitante=None, finalizado_explicito=False)
        if dudosos:
            info["actas_discrepantes"] = dudosos


async def importar(args):
    from marcadores_club import abrir_navegador
    from playwright.async_api import Error as ErrorNavegador, async_playwright

    competition_storage_slug("cadiz", args.temporada)
    informe = {"temporada": args.temporada, "archivos": [], "rechazados": []}
    lecturas = []
    async with async_playwright() as pw:
        browser = await abrir_navegador(pw)
        try:
            contexto = await browser.new_context(offline=True, java_script_enabled=False, service_workers="block")
            await contexto.route("**/*", lambda ruta: ruta.abort())
            pagina = await contexto.new_page()
            for archivo in sorted(set(args.archivos)):
                try:
                    registro, grupos = await leer_archivo(pagina, archivo, args.temporada, args.url_ficha)
                    informe["archivos"].append(registro)
                    lecturas.extend(grupos)
                except (ValueError, OSError, RuntimeError, ErrorNavegador) as error:
                    rechazo = {"archivo": archivo.name, "error": str(error)}
                    if not isinstance(error, OSError) and archivo.stat().st_size <= MAX_BYTES:
                        with archivo.open("rb") as fuente:
                            rechazo["sha256"] = hashlib.file_digest(fuente, "sha256").hexdigest()
                    informe["rechazados"].append(rechazo)
        finally:
            await browser.close()
    cotejar(lecturas)
    if lecturas:
        with AlmacenTemporada(args.base, args.temporada, semilla=args.semilla) as almacen:
            for info, partidos in lecturas:
                try:
                    info["cambios"] = almacen.guardar_grupo(partidos, info["categoria"], info["grupo"], info["fase"],
                                                            info["competicion"], info["url"], archivo=True,
                                                            url_documento=info["origen_documento"])
                    if almacen.incidencias:
                        info["incidencias"] = list(almacen.incidencias)
                except ValueError as error:
                    info["cambios"] = False
                    info["incidencias"] = [str(error)]
    return informe


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True, help="SQLite provincial de destino")
    parser.add_argument("--semilla", type=Path, help="copia SQLite pública de CENTRAL para inicializar una base nueva")
    parser.add_argument("--temporada", required=True, help="por ejemplo 2026-2027")
    parser.add_argument("--url-ficha", default=json.loads((RAIZ / "team_config.json").read_text())["club_results_url"],
                        help="URL oficial de la ficha de club guardada cuando corresponda")
    parser.add_argument("archivos", type=Path, nargs="+")
    args = parser.parse_args()
    informe = asyncio.run(importar(args))
    print(json.dumps(informe, ensure_ascii=False, indent=2))
    grupos = [g for a in informe["archivos"] for g in a["grupos"]]
    return int(bool(informe["rechazados"] or any(g.get("actas_discrepantes") or g.get("incidencias") for g in grupos)))


if __name__ == "__main__":
    sys.exit(main())
