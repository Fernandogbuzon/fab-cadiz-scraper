"""Recupera los marcadores públicos de ADESA pendientes en CLUB, sin leer CENTRAL."""
import asyncio
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from scraper_common import es_equipo_del_club, extraer_partidos_pagina, fecha_iso, slugify
from scraper_schedule import MADRID

ENDPOINT = "https://adesa80.com/api/jobs/marcadores-fab"
MAX_GRUPOS = 12


class SinRedirecciones(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # El token de publicación sólo se envía al endpoint configurado.


def api_club(datos=None):
    token = os.environ.get("FAB_MARCADORES_TOKEN")
    if not token:
        raise ValueError("Falta FAB_MARCADORES_TOKEN")
    cuerpo = None if datos is None else json.dumps(datos).encode("utf-8")
    peticion = Request(ENDPOINT, data=cuerpo, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with build_opener(SinRedirecciones()).open(peticion, timeout=30) as respuesta:
        return json.load(respuesta)


class FuenteRestringida(RuntimeError):
    pass


def comprobar_respuesta(respuesta, url):
    if respuesta is None:
        raise RuntimeError("La FAB no devolvió respuesta a la navegación")
    estado = respuesta.status
    if estado in (401, 403, 429) or respuesta.headers.get("cf-mitigated") == "challenge":
        raise FuenteRestringida(f"Acceso restringido en la FAB (HTTP {estado})")
    origen, destino = urlsplit(url), urlsplit(respuesta.url)
    if estado != 200 or (destino.scheme, destino.netloc, unquote(destino.path).rstrip("/")) != (
        origen.scheme, origen.netloc, unquote(origen.path).rstrip("/")
    ):
        raise RuntimeError(f"No se pudo verificar la página de competición (HTTP {estado})")


def opcion_unica(opciones, nombre):
    candidatas = [o["value"] for o in opciones if o["value"] and slugify(o["text"]) == slugify(nombre)]
    if not nombre or len(candidatas) != 1:
        raise ValueError(f"Opción ausente o ambigua en la FAB: {nombre}")
    return candidatas[0]


async def leer_grupo(pagina, url, categoria, fase, grupo):
    # Postbacks nativos de Web Forms. Se comprueba cada respuesta y el contexto final.
    respuesta = await pagina.goto(url, wait_until="domcontentloaded")
    comprobar_respuesta(respuesta, url)
    selecciones = []
    for campo, nombre in (("DDLCategorias", categoria), ("DDLFases", fase), ("DDLGrupos", grupo)):
        selector = pagina.locator(f'select[name$="${campo}"]')
        await selector.wait_for(state="visible")
        opciones = await selector.locator("option").evaluate_all(
            "opts => opts.map(o => ({value: o.value, text: o.textContent.trim()}))"
        )
        valor = opcion_unica(opciones, nombre)
        if await selector.input_value() != valor:
            async with pagina.expect_navigation(wait_until="domcontentloaded") as carga:
                await selector.select_option(valor)
            comprobar_respuesta(await carga.value, url)
        selecciones.append((selector, valor))
    for selector, valor in selecciones:
        if await selector.input_value() != valor:
            raise RuntimeError("La FAB cambió los filtros del grupo solicitado")
    pestana = pagina.locator("#calendario-tab")
    if await pestana.count() and await pestana.get_attribute("aria-selected") != "true":
        await pestana.click()
    await pagina.locator("#calendario header.nombre_tabla").first.wait_for(state="attached")
    return await extraer_partidos_pagina(pagina)


def clave_partido(partido):
    # Respeta orientación, puntuación y distintivos de las distintas inscripciones.
    local = " ".join(partido["local"].casefold().split())
    visitante = " ".join(partido["visitante"].casefold().split())
    return fecha_iso(partido["fecha"]), local, visitante


def jornada_compatible(candidato, fila):
    a, b = candidato.get("jornada"), fila.get("jornada")
    if not a or not b:
        return True
    patron = r"\bjornada\s*(?:n[º°o.]?\s*)?(\d{1,3})\b"
    numeros = [re.search(patron, texto, re.I) for texto in (a, b)]
    if all(numeros):
        return int(numeros[0][1]) == int(numeros[1][1])
    return slugify(a) == slugify(b)


def turno_actual():
    ahora = datetime.now(MADRID)
    return ahora.date().toordinal() * 4 + sum(ahora.hour >= hora for hora in (9, 13, 17, 21)) - 1


async def recuperar(partidos, config, leer, publicar, *, turno=None):
    urls = defaultdict(list)
    for url in config["competitions"]:
        forma = urlsplit(url)
        if forma.scheme == "https" and forma.netloc == "www.andaluzabaloncesto.org" and re.fullmatch(
            r"/cadiz/delegacion-competicion-\d+/[^/]+", forma.path
        ) and not forma.query and not forma.fragment:
            urls[slugify(unquote(forma.path.split("/")[-1]))].append(url)
    grupos = defaultdict(list)
    errores = []
    for p in partidos:
        competicion = urls.get(slugify(p["competicion"]), [])
        if (len(competicion) != 1 or p["temporada"] != config["season"]
                or not any(es_equipo_del_club(p[lado], config["team_name"]) for lado in ("local", "visitante"))):
            errores.append(f"Partido {p['id']} sin correspondencia con el club y la competición configurados")
            continue
        grupos[competicion[0], p["categoria"], p["fase"], p["grupo"]].append(p)

    guardados = 0
    orden = sorted(grupos)
    if orden:
        inicio = (turno_actual() if turno is None else turno) % len(orden)
        orden = (orden[inicio:] + orden[:inicio])[:MAX_GRUPOS]
    for contexto in orden:
        candidatos = grupos[contexto]
        try:
            if len({p["group_id"] for p in candidatos}) != 1:
                raise ValueError("Varios grupos de CLUB tienen el mismo contexto federativo")
            filas = await leer(*contexto)
            if not filas:
                raise ValueError("La FAB no devolvió partidos para este grupo")
        except FuenteRestringida as error:
            errores.append(str(error))
            break  # Todas las competiciones se consultan en el mismo sitio.
        except Exception as error:
            errores.append(f"{contexto}: {error}")
            continue
        por_partido = defaultdict(list)
        for fila in filas:
            por_partido[clave_partido(fila)].append(fila)
        repeticiones = Counter(map(clave_partido, candidatos))
        for candidato in candidatos:
            clave = clave_partido(candidato)
            coincidencias = por_partido.get(clave, [])
            if not all(clave) or repeticiones[clave] > 1 or len(coincidencias) > 1:
                errores.append(f"Identidad ambigua o incompleta para {candidato['id']}")
                continue
            if not coincidencias:
                print(f"{candidato['id']}: el encuentro no figura en el grupo consultado")
                continue
            fila = coincidencias[0]
            if not jornada_compatible(candidato, fila):
                errores.append(f"Jornada diferente para {candidato['id']}")
                continue
            local, visitante = fila["marcador_local"], fila["marcador_visitante"]
            if not fila["es_resultado"] or not all(type(v) is int and 0 <= v <= 999 for v in (local, visitante)):
                continue
            if local == visitante == 0 and not fila.get("finalizado_explicito"):
                print(f"{candidato['id']}: 0–0 sin cierre acreditado en la fila de la FAB")
                continue
            resultado = {k: candidato[k] for k in ("id", "group_id", "fecha", "local", "visitante")}
            resultado.update(marcador_local=local, marcador_visitante=visitante, fuente=contexto[0])
            try:
                if publicar({"resultados": [resultado]}).get("guardados") != 1:
                    raise ValueError("CLUB no ha confirmado la entrega")
                guardados += 1
                print(f"{candidato['id']}: confirmado {local}–{visitante} en {contexto[0]}")
            except Exception as error:
                errores.append(f"Error al entregar {candidato['id']}: {error}")
    print(f"{len(partidos)} candidatos de CLUB, {guardados} marcadores entregados")
    return errores


async def main(comprobar=False):
    partidos = api_club()["partidos"]
    if not isinstance(partidos, list):
        raise ValueError("Respuesta de CLUB sin lista de partidos")
    if comprobar:
        print(f"{len(partidos)} partidos pendientes en CLUB")
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as salida:
                salida.write(f"pendientes={'true' if partidos else 'false'}\n")
        return
    if not partidos:
        print("CLUB no tiene marcadores pendientes en la ventana de recuperación.")
        return
    from playwright.async_api import async_playwright
    config = json.loads(Path(__file__).with_name("team_config.json").read_text(encoding="utf-8"))
    async with async_playwright() as pw:
        navegador = await pw.chromium.launch()
        try:
            pagina = await navegador.new_page(locale="es-ES", timezone_id="Europe/Madrid")
            pagina.set_default_timeout(15_000)
            async def leer(*contexto):
                return await leer_grupo(pagina, *contexto)
            errores = await recuperar(partidos, config, leer, api_club)
        finally:
            await navegador.close()
    if errores:
        raise RuntimeError("\n".join(errores))


if __name__ == "__main__":
    argumentos = argparse.ArgumentParser(description=__doc__)
    argumentos.add_argument("--comprobar", action="store_true", help="Sólo leer los candidatos de CLUB")
    try:
        asyncio.run(main(argumentos.parse_args().comprobar))
    except Exception as error:
        sys.exit(f"Recuperación de marcadores incompleta: {error}")
