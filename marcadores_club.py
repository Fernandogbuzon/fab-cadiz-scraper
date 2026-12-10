"""Recupera los marcadores públicos de ADESA pendientes en CLUB, sin leer CENTRAL."""
import asyncio
import argparse
from collections import Counter, defaultdict
from contextlib import AsyncExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import unquote, urlencode, urljoin, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from scraper_config import cargar_config, limites_temporada
from agenda_club import AgendaClub
from fab_navegacion import FuenteRestringida, abrir_pagina, comprobar_acceso, comprobar_verificacion, enviar_postback
from pausa_fab import registrar_restriccion
from scraper_common import es_equipo_del_club, extraer_partidos_pagina, fecha_iso, jornada_compatible, marcador_confirmado, sin_resultado_definitivo, slugify
from scraper_schedule import MADRID, utc_now

ENDPOINT = "https://adesa80.com/api/jobs/marcadores-fab"
MAX_GRUPOS = 12


class SinRedirecciones(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # El token de publicación sólo se envía al endpoint configurado.


def api_club(datos=None, *, temporada=None, agenda=False):
    token = os.environ.get("FAB_MARCADORES_TOKEN")
    if not token:
        raise ValueError("Falta FAB_MARCADORES_TOKEN")
    cuerpo = None if datos is None else json.dumps(datos).encode("utf-8")
    parametros = {"temporada": temporada} if temporada is not None else {}
    if agenda:
        parametros["agenda"] = "1"
    url = ENDPOINT + "?" + urlencode(parametros) if parametros else ENDPOINT
    peticion = Request(url, data=cuerpo, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with build_opener(SinRedirecciones()).open(peticion, timeout=30) as respuesta:
        return json.load(respuesta)


def comprobar_respuesta(respuesta, url):
    comprobar_acceso(respuesta)
    estado = respuesta.status
    origen, destino = urlsplit(url), urlsplit(respuesta.url)
    if estado != 200 or (destino.scheme, destino.netloc, unquote(destino.path).rstrip("/")) != (
        origen.scheme, origen.netloc, unquote(origen.path).rstrip("/")
    ):
        raise RuntimeError(f"No se pudo verificar la página de la FAB (HTTP {estado})")


def leer_ficha_club(url, club):
    forma = urlsplit(url)
    if not (forma.scheme == "https" and forma.netloc == "www.andaluzabaloncesto.org"
            and re.fullmatch(r"/cadiz/resultados-club-\d+/[^/]+", forma.path)
            and not forma.query and not forma.fragment):
        raise ValueError(f"URL de ficha FAB no válida: {url}")
    return extraer_ficha_club(leer_html_fab(url), club)


def leer_html_fab(url):
    try:
        with build_opener(SinRedirecciones()).open(url, timeout=30) as respuesta:
            comprobar_respuesta(respuesta, url)
            return respuesta.read().decode(respuesta.headers.get_content_charset() or "utf-8")
    except HTTPError as error:
        with error:
            comprobar_respuesta(error, url)
        raise


def estados_fila(fila):
    elementos = fila.xpath('descendant-or-self::*/@data-estado | descendant-or-self::*/@aria-label | '
                           'descendant-or-self::*/@title | descendant-or-self::*[contains(concat(" ",normalize-space(@class)," ")," estado ")]')
    return {(e if isinstance(e, str) else e.text_content()).strip().casefold() for e in elementos}


def comprobar_documento_fab(documento):
    comprobar_verificacion(documento.xpath("string(//title)"),
                           documento.xpath("boolean(//form[@id='challenge-form'] | //*[@id='challenge-running'])"))


def extraer_ficha_club(pagina, club, *, copia_manual=False):
    from lxml import html
    documento = html.fromstring(pagina, parser=html.HTMLParser(no_network=True))
    if not copia_manual:
        comprobar_documento_fab(documento)
    if copia_manual:
        ids = documento.xpath("//@id")
        if len(set(ids)) != len(ids):
            raise ValueError("Identificadores repetidos en la copia.")
    filas_leidas = 0
    nombres = documento.xpath('//article[contains(concat(" ", normalize-space(@class), " "), " tarjetas_equipos ")]/header/h5')
    if len(nombres) != 1 or slugify(nombres[0].text_content()) != slugify(club):
        raise ValueError("La ficha de la FAB no identifica al club configurado")
    calendario = documento.get_element_by_id("calendarios")
    grupos = {}
    for cabecera in calendario.xpath('.//header[starts-with(@id, "pestana_competicion_calendario_")]'):
        id_comp = cabecera.get("id").removeprefix("pestana_competicion_calendario_")
        nombre = slugify(cabecera.xpath("string(h4)"))
        comp = calendario.get_element_by_id(f"capa_competicion_calendario_{id_comp}")
        for cab_grupo in comp.xpath('./header[starts-with(@id, "pestana_calendario_")]'):
            etiquetas = re.split(r"\s+-\s+", cab_grupo.xpath("string(h4)").strip())
            if len(etiquetas) != 3:
                continue  # El calendario individual permite seleccionar los tres filtros por separado.
            contexto = (id_comp, nombre, *map(slugify, etiquetas))
            if contexto in grupos:
                raise ValueError(f"Grupo duplicado en la ficha FAB: {etiquetas}")
            grupo = comp.get_element_by_id(cab_grupo.get("id").replace("pestana_", "capa_", 1))
            filas = grupos[contexto] = []
            for jornada in grupo.xpath("./header[h5]"):
                tabla = jornada.getnext()
                if tabla is None or tabla.tag != "table":
                    raise ValueError("Jornada sin tabla en la ficha FAB")
                for fila in tabla.xpath("./tbody/tr"):
                    filas_leidas += 1
                    celdas = fila.xpath("./td")
                    if (len(celdas) != 6 or "puntos_locales" not in celdas[1].classes
                            or "puntos_visitantes" not in celdas[2].classes):
                        raise ValueError("Fila de calendario ilegible en la ficha FAB")
                    local, ml, mv, visitante = (c.text_content().strip() for c in celdas[:4])
                    completos = bool(re.fullmatch(r"[0-9]{1,3}", ml) and re.fullmatch(r"[0-9]{1,3}", mv))
                    if copia_manual and not completos and (ml not in ("", "-") or mv not in ("", "-")):
                        raise ValueError("Marcador parcial o ilegible en la copia.")
                    if not any(es_equipo_del_club(equipo, club) for equipo in (local, visitante)):
                        if copia_manual and completos:
                            raise ValueError("El marcador no es del club.")
                        continue
                    estados = estados_fila(fila)
                    if completos and sin_resultado_definitivo(estados):
                        if copia_manual:
                            raise ValueError("La copia incluye un marcador con un estado no definitivo.")
                        completos = False
                    cierre = bool(estados & {"finalizado", "partido finalizado", "resultado final"})
                    filas.append(dict(local=local, visitante=visitante, fecha=celdas[4].xpath("string(strong/text()[1])").strip(),
                                      jornada=jornada.xpath("string(h5)").strip(), es_resultado=completos,
                                      marcador_local=int(ml) if completos else None, marcador_visitante=int(mv) if completos else None,
                                      finalizado_explicito=cierre))
    if copia_manual and filas_leidas != len(documento.xpath("//tr[td]")):
        raise ValueError("Filas fuera del calendario validado.")
    if not grupos:
        raise ValueError("La FAB no devolvió calendarios en la ficha del club")
    return grupos


def opcion_unica(opciones, nombre):
    candidatas = [o["value"] for o in opciones if o["value"] and slugify(o["text"]) == slugify(nombre)]
    if not nombre or len(candidatas) != 1:
        raise ValueError(f"Opción ausente o ambigua en la FAB: {nombre}")
    return candidatas[0]


async def leer_grupo(pagina, url, categoria, fase, grupo):
    # Postbacks nativos de Web Forms. Se comprueba cada respuesta y el contexto final.
    respuesta = await abrir_pagina(pagina, url)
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
            respuesta = await enviar_postback(pagina, selector, valor, url)
            comprobar_respuesta(respuesta, url)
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


def turno_actual():
    ahora = datetime.now(MADRID)
    return ahora.date().toordinal() * 4 + sum(ahora.hour >= hora for hora in (9, 13, 17, 21)) - 1


def entregar_coincidencias(candidatos, filas, fuente, publicar, errores):
    guardados = 0
    sin_confirmar = []
    por_partido = defaultdict(list)
    for fila in filas:
        por_partido[clave_partido(fila)].append(fila)
    repeticiones = Counter(map(clave_partido, candidatos))
    for candidato in candidatos:
        clave = clave_partido(candidato)
        coincidencias = por_partido.get(clave, [])
        if len(coincidencias) > 1 and candidato.get("jornada") and all(f.get("jornada") for f in coincidencias):
            misma_jornada = [f for f in coincidencias if jornada_compatible(candidato, f)]
            if len(misma_jornada) == 1:
                coincidencias = misma_jornada
        if not all(clave) or repeticiones[clave] > 1 or len(coincidencias) > 1:
            errores.append(f"Identidad ambigua o incompleta para {candidato['id']}")
            continue
        if not coincidencias:
            sin_confirmar.append(candidato)
            continue
        fila = coincidencias[0]
        if not jornada_compatible(candidato, fila):
            errores.append(f"Jornada diferente para {candidato['id']}")
            continue
        local, visitante = fila["marcador_local"], fila["marcador_visitante"]
        if not marcador_confirmado(fila):
            sin_confirmar.append(candidato)
            continue
        resultado = {k: candidato[k] for k in ("id", "group_id", "fecha", "local", "visitante", "temporada")}
        resultado.update(marcador_local=local, marcador_visitante=visitante, fuente=fuente)
        try:
            if publicar({"resultados": [resultado]}).get("guardados") != 1:
                raise ValueError("CLUB no ha confirmado la entrega")
            guardados += 1
            print(f"{candidato['id']}: confirmado {local}–{visitante} en {fuente}")
        except Exception as error:
            errores.append(f"Error al entregar {candidato['id']}: {error}")
    return guardados, sin_confirmar


def identidad_competicion(url):
    forma = urlsplit(url)
    if forma.scheme == "https" and forma.netloc == "www.andaluzabaloncesto.org" and not forma.query and not forma.fragment:
        ruta = re.fullmatch(r"/cadiz/delegacion-competicion-([0-9]+)/([^/]+)/?", forma.path)
        if ruta:
            return ruta[1], slugify(unquote(ruta[2]))
    return None


def leer_indice_competiciones():
    from lxml import html
    indice = "https://www.andaluzabaloncesto.org/cadiz/"
    documento = html.fromstring(leer_html_fab(indice))
    comprobar_documento_fab(documento)
    urls = defaultdict(set)
    for enlace in documento.xpath('//a[contains(@href, "delegacion-competicion-")]'):
        url = urljoin(indice, enlace.get("href")).rstrip("/")
        identidad = identidad_competicion(url)
        if identidad:
            for nombre in (identidad[1], slugify(enlace.text_content())):
                if nombre:
                    urls[nombre].add(url)
    if not urls:
        raise ValueError("El índice de la FAB no contiene competiciones")
    return urls


async def recuperar(partidos, config, leer, publicar, *, turno=None, solo_ficha=False, agenda=None):
    urls = defaultdict(set)
    for url in config["competitions"]:
        identidad = identidad_competicion(url)
        if identidad:
            urls[identidad[1]].add(url)
    descubrir = config.get("discover_club_competitions", False)
    grupos = defaultdict(list)
    errores = []
    for p in partidos:
        contexto = tuple(slugify(p[campo]) for campo in ("competicion", "categoria", "fase", "grupo"))
        if (not all(contexto) or (not descubrir and len(urls.get(contexto[0], ())) != 1) or p["temporada"] != config["season"]
                or not any(es_equipo_del_club(p[lado], config["team_name"]) for lado in ("local", "visitante"))):
            errores.append(f"Partido {p['id']} sin correspondencia con el club y la competición configurados")
            continue
        grupos[contexto].append(p)

    ficha = config.get("club_results_url")
    por_contexto = defaultdict(dict)
    if ficha and grupos:
        try:
            for (id_comp, *filtros), filas in leer_ficha_club(ficha, config["team_name"]).items():
                por_contexto[tuple(filtros)][id_comp] = filas
        except FuenteRestringida:
            raise
        except Exception as error:
            if solo_ficha:
                raise
            print(f"No se pudo leer la ficha del club. Se comprobarán los calendarios individuales. {error}")
        else:
            if agenda is not None and not solo_ficha:
                agenda.ficha_disponible(utc_now())
    guardados = 0
    pendientes = {}
    for contexto, candidatos in grupos.items():
        if len({p["group_id"] for p in candidatos}) != 1:
            errores.append(f"{contexto}: varios grupos de CLUB tienen el mismo contexto federativo")
            continue
        coincidencias = por_contexto.get(contexto, {})
        if not descubrir:
            ids = {identidad_competicion(url)[0] for url in urls[contexto[0]]}
            coincidencias = {id_comp: filas for id_comp, filas in coincidencias.items() if id_comp in ids}
        if len(coincidencias) > 1:
            errores.append(f"{contexto}: varias competiciones en la ficha FAB")
            continue
        if coincidencias:
            filas = next(iter(coincidencias.values()))
            entregados, candidatos = entregar_coincidencias(candidatos, filas, ficha, publicar, errores)
            guardados += entregados
        if candidatos and not solo_ficha:
            pendientes[contexto] = candidatos

    vigentes = {}
    if pendientes and descubrir:
        try:
            vigentes = leer_indice_competiciones()
        except FuenteRestringida:
            raise
        except Exception as error:
            print(f"No se pudo leer el índice de competiciones de la FAB. Se comprobarán las URL configuradas. {error}")
    orden = sorted(pendientes)
    if orden:
        inicio = (turno_actual() if turno is None else turno) % len(orden)
        orden = (orden[inicio:] + orden[:inicio])[:MAX_GRUPOS]
    for contexto in orden:
        candidatos = pendientes[contexto]
        opciones = vigentes.get(contexto[0]) or urls.get(contexto[0], set())
        if descubrir and contexto in por_contexto:
            opciones = {url for url in opciones if identidad_competicion(url)[0] in por_contexto[contexto]}
        if len(opciones) != 1:
            errores.append(f"{contexto}: falta una URL individual inequívoca en la FAB")
            continue
        url = next(iter(opciones))
        primero = candidatos[0]
        try:
            filas = await leer(url, primero["categoria"], primero["fase"], primero["grupo"])
            if not filas:
                raise ValueError("La FAB no devolvió partidos para este grupo")
        except FuenteRestringida as error:
            errores.append(error)
            break  # Todas las competiciones se consultan en el mismo sitio.
        except Exception as error:
            errores.append(f"{contexto}: {error}")
            continue
        entregados, sin_confirmar = entregar_coincidencias(candidatos, filas, url, publicar, errores)
        guardados += entregados
        for candidato in sin_confirmar:
            print(f"{candidato['id']}: sin marcador confirmado en el grupo consultado")
    print(f"{len(partidos)} candidatos de CLUB, {guardados} marcadores entregados")
    return errores


async def abrir_navegador(pw):
    # Actions proporciona Chrome estable. En local se usa el Chromium de Playwright.
    return await pw.chromium.launch(channel=os.environ.get("FAB_CANAL_NAVEGADOR"))


async def main(comprobar=False, *, temporada=None):
    config = cargar_config()
    curso_actual = temporada is None or temporada == config["season"]
    if temporada is not None:
        limites_temporada(temporada)
        config = {**config, "season": temporada}
    rapido = os.environ.get("FAB_RITMO_CLUB") == "rapido"
    ruta_agenda = os.environ.get("FAB_ESTADO_CLUB")
    agenda = AgendaClub(ruta_agenda) if ruta_agenda and curso_actual else None
    ahora = utc_now()
    archivo = os.environ.get("FAB_PENDIENTES_ARCHIVO")
    if rapido and (agenda is None or not agenda.activos(ahora)):
        print("Sin encuentro en ventana rápida con agenda y acceso a la ficha comprobados.")
        partidos = []
    elif archivo and not comprobar:
        if Path(archivo).name != archivo or not archivo.startswith("fab-pendientes-"):
            raise ValueError("Nombre de archivo temporal de candidatos no válido")
        ruta = Path(os.environ["RUNNER_TEMP"]) / archivo
        try:
            partidos = json.loads(ruta.read_text(encoding="utf-8"))
        finally:
            ruta.unlink(missing_ok=True)
    else:
        if rapido and not comprobar:
            raise ValueError("La recuperación rápida necesita los pendientes de esta ejecución.")
        if comprobar and agenda is not None and not rapido:
            try:
                agenda.actualizar(api_club(agenda=True), ahora)
            except (OSError, ValueError) as error:
                print(f"No se pudo renovar la agenda rápida. Continúa la recuperación general. {error}")
        partidos = api_club(temporada=config["season"])["partidos"]
    if not isinstance(partidos, list):
        raise ValueError("Respuesta de CLUB sin lista de partidos")
    if rapido and agenda is not None:
        partidos = agenda.pendientes_rapidos(partidos, ahora, lista_completa=comprobar)
    if comprobar:
        print(f"{len(partidos)} partidos pendientes en CLUB")
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as salida:
                salida.write(f"temporada={config['season']}\n")
                if partidos and os.environ.get("RUNNER_TEMP"):
                    # NamedTemporaryFile crea un archivo privado y único para esta ejecución.
                    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.environ["RUNNER_TEMP"],
                                            prefix="fab-pendientes-", delete=False) as temporal:
                        json.dump(partidos, temporal, ensure_ascii=False)
                    salida.write(f"archivo={Path(temporal.name).name}\n")
                salida.write(f"pendientes={'true' if partidos else 'false'}\n")
        return
    if not partidos:
        print("CLUB no tiene marcadores pendientes en la ventana de recuperación.")
        return
    async with AsyncExitStack() as recursos:
        pagina = None

        async def leer(*contexto):
            nonlocal pagina
            if pagina is None:
                from playwright.async_api import async_playwright
                pw = await recursos.enter_async_context(async_playwright())
                navegador = await abrir_navegador(pw)
                recursos.push_async_callback(navegador.close)
                pagina = await navegador.new_page(locale="es-ES", timezone_id="Europe/Madrid")
                pagina.set_default_timeout(15_000)
            return await leer_grupo(pagina, *contexto)

        try:
            errores = await recuperar(partidos, config, leer, api_club, solo_ficha=rapido, agenda=agenda)
            for error in errores:
                if isinstance(error, FuenteRestringida):
                    raise error
        except Exception as error:
            if isinstance(error, FuenteRestringida):
                registrar_restriccion(error.retry_after)
            if agenda is not None:
                agenda.interrumpir_rapidos()
            raise
    if errores:
        raise RuntimeError("\n".join(map(str, errores)))


if __name__ == "__main__":
    argumentos = argparse.ArgumentParser(description=__doc__)
    argumentos.add_argument("--comprobar", action="store_true", help="Sólo leer los candidatos de CLUB")
    argumentos.add_argument("--temporada", default=os.environ.get("FAB_TEMPORADA") or None,
                            help="Temporada del calendario de CLUB en formato YYYY-YYYY")
    opciones = argumentos.parse_args()
    try:
        asyncio.run(main(opciones.comprobar, temporada=opciones.temporada))
    except Exception as error:
        sys.exit(f"Recuperación de marcadores incompleta: {error}")
