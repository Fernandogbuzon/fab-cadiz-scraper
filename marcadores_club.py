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
from urllib.parse import unquote, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from agenda_club import AgendaClub
from fab_navegacion import FuenteRestringida, abrir_pagina, comprobar_acceso, comprobar_verificacion, enviar_postback
from pausa_fab import leer_pausa, registrar_restriccion
from scraper_common import CONTACTO, es_equipo_del_club, extraer_partidos_pagina, fecha_iso, marcador_confirmado, sin_resultado_definitivo, slugify
from scraper_schedule import MADRID, utc_now

ENDPOINT = "https://adesa80.com/api/jobs/marcadores-fab"
MAX_GRUPOS = 12


class SinRedirecciones(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # El token de publicación sólo se envía al endpoint configurado.


def api_club(datos=None, *, agenda=False):
    token = os.environ.get("FAB_MARCADORES_TOKEN")
    if not token:
        raise ValueError("Falta FAB_MARCADORES_TOKEN")
    cuerpo = None if datos is None else json.dumps(datos).encode("utf-8")
    url = ENDPOINT + "?agenda=1" if agenda else ENDPOINT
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


def leer_ficha_club(url, club, *, conservar_nodos=False, otros_equipos=None):
    forma = urlsplit(url)
    if not (forma.scheme == "https" and forma.netloc == "www.andaluzabaloncesto.org"
            and re.fullmatch(r"/cadiz/resultados-club-\d+/[^/]+", forma.path)
            and not forma.query and not forma.fragment):
        raise ValueError(f"URL de ficha FAB no válida: {url}")
    try:
        lector = build_opener(SinRedirecciones())
        # Identificar la consulta pública sin cookies, credenciales de CLUB ni reintentos.
        lector.addheaders = [("User-Agent", "ADESA80-Resultados/1.0 (+https://adesa80.com/resultados/cadiz)")]
        with lector.open(url, timeout=30) as respuesta:
            comprobar_respuesta(respuesta, url)
            pagina = respuesta.read().decode(respuesta.headers.get_content_charset() or "utf-8")
    except HTTPError as error:
        with error:
            comprobar_respuesta(error, url)
        raise
    return extraer_ficha_club(pagina, club, conservar_nodos=conservar_nodos, otros_equipos=otros_equipos,
                              url_ficha=url, respuesta=respuesta)


def estados_fila(fila):
    elementos = fila.xpath('descendant-or-self::*/@data-estado | descendant-or-self::*/@aria-label | '
                           'descendant-or-self::*/@title | descendant-or-self::*[contains(concat(" ",normalize-space(@class)," ")," estado ")]')
    for nodo in fila.xpath('descendant-or-self::*[@class]'):
        elementos.extend(nodo.classes)
        if {"estado-partido", "estado_partido"}.intersection(nodo.classes):
            elementos.append(nodo.text_content())
    return {(e if isinstance(e, str) else e.text_content()).strip().casefold() for e in elementos}


def extraer_ficha_club(pagina, club, *, copia_manual=False, conservar_nodos=False, otros_equipos=None,
                       url_ficha=None, respuesta=None):
    from lxml import html
    documento = html.fromstring(pagina, parser=html.HTMLParser(no_network=True))
    if not copia_manual:
        comprobar_verificacion(documento.xpath("string(//title)"),
                               documento.xpath("boolean(//form[@id='challenge-form'] | //*[@id='challenge-running'])"),
                               respuesta=respuesta)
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
    paneles_provinciales = {}
    if otros_equipos is not None and not copia_manual and url_ficha:
        from scripts.importar_calendarios_guardados import calendarios
        try:
            origen, paneles = calendarios(documento, url_ficha)
            if origen == url_ficha and len(documento.xpath('//*[@id="calendarios"]')) == 1:
                paneles_provinciales = {panel: (comp, cat, fase, grupo, url) for comp, cat, fase, grupo, url, panel in paneles}
        except ValueError:
            print("La ficha no acredita los grupos en el índice de Cádiz para la publicación provincial.")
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
            otras_filas = None
            if grupo in paneles_provinciales:
                otras_filas = otros_equipos[paneles_provinciales[grupo]] = []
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
                    del_club = any(es_equipo_del_club(equipo, club) for equipo in (local, visitante))
                    if not del_club:
                        if copia_manual and completos:
                            raise ValueError("El marcador no es del club.")
                        if otras_filas is None:
                            continue
                    estados = estados_fila(fila)
                    if completos and sin_resultado_definitivo(estados):
                        if copia_manual:
                            raise ValueError("La copia incluye un marcador con un estado no definitivo.")
                        completos = False
                    cierre = bool(estados & {"finalizado", "partido finalizado", "resultado final"})
                    partido = dict(local=local, visitante=visitante, fecha=celdas[4].xpath("string(strong/text()[1])").strip(),
                                   jornada=jornada.xpath("string(h5)").strip(), es_resultado=completos,
                                   marcador_local=int(ml) if completos else None, marcador_visitante=int(mv) if completos else None,
                                   finalizado_explicito=cierre)
                    if not del_club:
                        otras_filas.append(partido)
                        continue
                    if url_ficha and not copia_manual:
                        hora = celdas[4].xpath("string(./strong/br[1]/following-sibling::text()[1])").strip()
                        if re.fullmatch(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]", hora):
                            partido["hora"] = hora
                    if not completos and any(t not in ("", "-") for t in (ml, mv)):
                        partido["tanteo_parcial"] = True
                    if conservar_nodos and completos:
                        partido["fila_html"] = fila
                    filas.append(partido)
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


def partidos_de_otros_clubes(grupos, urls, temporada):
    partidos = []
    inicio, fin = (anio + "-07-01" for anio in temporada.split("-"))
    for (competicion, categoria, fase, grupo, url), filas in grupos.items():
        if url not in urls.get(slugify(competicion), []):
            continue
        filas = [fila for fila in filas if re.fullmatch(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}", fila["fecha"])]
        repeticiones = Counter(map(clave_partido, filas))
        for fila in filas:
            clave = clave_partido(fila)
            if not all(clave) or not inicio <= clave[0] < fin or repeticiones[clave] != 1 or not marcador_confirmado(fila):
                continue
            textos = (competicion, categoria, fase, grupo, fila["jornada"], fila["local"], fila["visitante"])
            if any(not t or len(t) > 200 or not t.isprintable() or "<" in t or ">" in t or CONTACTO.search(t) for t in textos):
                continue
            partidos.append(dict(competicion=competicion, categoria=categoria, fase=fase, grupo=grupo,
                                 url_competicion=url, jornada=fila["jornada"],
                                 fecha=datetime.fromisoformat(clave[0]).strftime("%d/%m/%Y"),
                                 local=fila["local"], visitante=fila["visitante"], marcador_local=fila["marcador_local"],
                                 marcador_visitante=fila["marcador_visitante"], finalizado_explicito=fila["finalizado_explicito"]))
    return partidos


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


def id_registro(partido):
    valor = partido.get("id")
    if isinstance(valor, str) and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", valor, re.I):
        return valor.lower()
    return "omitido"


def diagnostico_pendiente(candidato, filas, candidatos):
    """Explica sólo la ficha ya leída. Una posible reprogramación no es un recibo de CLUB."""
    registro = {"id": id_registro(candidato)}
    if filas is None:
        return dict(registro, motivo="grupo_ausente")
    fecha, local, visitante = clave_partido(candidato)
    exactas = [f for f in filas if clave_partido(f) == (fecha, local, visitante)]
    if exactas:
        fila = exactas[0]
        motivo = "tanteo_parcial" if fila.get("tanteo_parcial") else "sin_marcador"
        if fila.get("marcador_local") == fila.get("marcador_visitante") == 0:
            motivo = "cero_sin_cierre"
        return dict(registro, motivo=motivo)

    # Para proponer una fecha se exige jornada reconocible en ambos lados,
    # además de un único cruce en el grupo de la ficha y en CLUB.
    def numero(f):
        etiqueta = re.fullmatch(r"jornada\s+([0-9]{1,3})(?:\s*[-–]\s*[0-9]{1,2}/[0-9]{1,2}/[0-9]{4})?",
                                 (f.get("jornada") or "").strip(), re.I)
        return int(etiqueta[1]) if etiqueta else None

    ronda = numero(candidato)
    if ronda is None:
        return dict(registro, motivo="sin_jornada")
    jornada = [f for f in filas if numero(f) == ronda]
    if not jornada:
        return dict(registro, motivo="jornada_ausente")
    if len(jornada) != 1 or sum(numero(f) == ronda for f in candidatos) != 1:
        return dict(registro, motivo="jornada_ambigua")
    fila = jornada[0]
    nueva, local_fab, visitante_fab = clave_partido(fila)
    if (local_fab, visitante_fab) == (visitante, local):
        return dict(registro, motivo="localia_invertida")
    if (local_fab, visitante_fab) != (local, visitante):
        return dict(registro, motivo="rival_distinto" if local == local_fab or visitante == visitante_fab else "cruce_distinto")
    if not nueva:
        return dict(registro, motivo="sin_fecha_fab")
    registro.update(motivo="fecha_distinta", fecha_club=fecha, fecha_fab=nueva)
    temporada = re.fullmatch(r"([0-9]{4})-([0-9]{4})", candidato.get("temporada") or "")
    hoy = utc_now().astimezone(MADRID).date().isoformat()
    if (registro["id"] != "omitido" and temporada and temporada[1] + "-07-01" <= nueva < temporada[2] + "-07-01"
            and (nueva < hoy or (nueva == hoy and fila.get("finalizado_explicito") is True))
            and sum(clave_partido(f) == (nueva, local, visitante) for f in filas) == 1
            and not any(clave_partido(f) == (nueva, local, visitante) for f in candidatos)
            and marcador_confirmado(fila)):
        registro["propuesta_para_cotejo"] = [fila["marcador_local"], fila["marcador_visitante"]]
    return registro


def entregar_coincidencias(candidatos, filas, fuente, publicar, errores, *, confirmados_ficha=None, recibos_web=None):
    guardados = 0
    sin_confirmar = []
    por_partido = defaultdict(list)
    for fila in filas:
        por_partido[clave_partido(fila)].append(fila)
    repeticiones = Counter(map(clave_partido, candidatos))
    for candidato in candidatos:
        identificador = id_registro(candidato)
        clave = clave_partido(candidato)
        coincidencias = por_partido.get(clave, [])
        if not all(clave) or repeticiones[clave] > 1 or len(coincidencias) > 1:
            errores.append(f"Identidad ambigua o incompleta para {identificador}")
            continue
        if not coincidencias:
            sin_confirmar.append(candidato)
            continue
        fila = coincidencias[0]
        if not jornada_compatible(candidato, fila):
            errores.append(f"Jornada diferente para {identificador}")
            continue
        local, visitante = fila["marcador_local"], fila["marcador_visitante"]
        if not fila["es_resultado"] or not all(type(v) is int and 0 <= v <= 999 for v in (local, visitante)):
            sin_confirmar.append(candidato)
            continue
        if local == visitante == 0 and not fila.get("finalizado_explicito"):
            print(f"{identificador}: 0–0 sin cierre acreditado en la fila de la FAB")
            sin_confirmar.append(candidato)
            continue
        resultado = {k: candidato[k] for k in ("id", "group_id", "fecha", "local", "visitante")}
        resultado.update(marcador_local=local, marcador_visitante=visitante, fuente=fuente)
        try:
            if publicar({"resultados": [resultado]}).get("guardados") != 1:
                raise ValueError("CLUB no ha confirmado la entrega")
            guardados += 1
            if confirmados_ficha is not None:
                confirmados_ficha.append((candidato, fila, resultado))
            if recibos_web is not None:
                # La web acepta el mismo recibo que CLUB y coteja también la jornada de su edición vigente.
                recibos_web.append(dict(resultado, jornada=candidato.get("jornada"), jornada_fab=fila.get("jornada"),
                                        finalizado_explicito=fila.get("finalizado_explicito") is True))
            print(f"{identificador}: confirmado {local}–{visitante} en {fuente}")
        except Exception as error:
            errores.append(f"Error al entregar {identificador}: {error}")
    return guardados, sin_confirmar


async def recuperar(partidos, config, leer, publicar, *, turno=None, solo_ficha=False, agenda=None, carpeta_d1=None,
                    recibos_web=None, partidos_ficha=None, citas_ficha=None):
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
            errores.append(f"Partido {id_registro(p)} sin correspondencia con el club y la competición configurados")
            continue
        grupos[competicion[0], p["categoria"], p["fase"], p["grupo"]].append(p)

    ficha = config.get("club_results_url")
    por_grupo = {}
    confirmados_ficha = [] if carpeta_d1 is not None else None
    if ficha and grupos:
        otros_equipos = {}
        opciones = {"otros_equipos": otros_equipos} if partidos_ficha is not None else {}
        try:
            por_grupo = leer_ficha_club(ficha, config["team_name"], conservar_nodos=carpeta_d1 is not None, **opciones)
        except FuenteRestringida:
            raise
        except Exception as error:
            if solo_ficha:
                raise
            print(f"No se pudo leer la ficha del club. Se comprobarán los calendarios individuales. {error}")
        else:
            if agenda is not None:
                agenda.ficha_disponible(utc_now())
            if partidos_ficha is not None:
                partidos_ficha.extend(partidos_de_otros_clubes(otros_equipos, urls, config["season"]))
            if citas_ficha is not None:
                from scripts.horarios_ficha import observaciones
                citas_ficha.extend(observaciones(por_grupo, config, utc_now()))
    guardados = 0
    pendientes = {}
    for contexto, candidatos in grupos.items():
        if len({p["group_id"] for p in candidatos}) != 1:
            errores.append(f"{contexto}: varios grupos de CLUB tienen el mismo contexto federativo")
            continue
        if ficha:
            url, categoria, fase, grupo = contexto
            ruta = urlsplit(url).path.split("/")
            referencia = (ruta[-2].removeprefix("delegacion-competicion-"), slugify(unquote(ruta[-1])),
                          slugify(categoria), slugify(fase), slugify(grupo))
            filas = por_grupo.get(referencia)
            entregados, candidatos = entregar_coincidencias(candidatos, filas or [], ficha, publicar,
                                                           errores, confirmados_ficha=confirmados_ficha, recibos_web=recibos_web)
            if por_grupo:
                for candidato in candidatos:
                    registro = diagnostico_pendiente(candidato, filas, grupos[contexto])
                    print("PENDIENTE_FICHA", json.dumps(registro, sort_keys=True))
            guardados += entregados
        if candidatos and not solo_ficha:
            pendientes[contexto] = candidatos

    if confirmados_ficha:
        # Sólo la ficha tiene filas nativas reproducibles. Un fallo de D1 no altera la cola de CLUB.
        try:
            from scripts.preparar_ficha_club import guardar_confirmados_d1
            guardar_confirmados_d1(confirmados_ficha, config, carpeta_d1)
            estado_d1 = "listo"
        except Exception:
            # Los diagnósticos del parser pueden contener texto de la ficha original.
            print("No se pudieron preparar todos los fragmentos públicos para D1.")
            estado_d1 = "incompleto"
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as salida:
                salida.write(f"d1={estado_d1}\n")

    orden = sorted(pendientes)
    if orden:
        inicio = (turno_actual() if turno is None else turno) % len(orden)
        orden = (orden[inicio:] + orden[:inicio])[:MAX_GRUPOS]
    for contexto in orden:
        candidatos = pendientes[contexto]
        try:
            filas = await leer(*contexto)
            if not filas:
                raise ValueError("La FAB no devolvió partidos para este grupo")
        except FuenteRestringida as error:
            errores.append(error)
            break  # Todas las competiciones se consultan en el mismo sitio.
        except Exception as error:
            errores.append(f"{contexto}: {error}")
            continue
        entregados, sin_confirmar = entregar_coincidencias(candidatos, filas, contexto[0], publicar, errores,
                                                           recibos_web=recibos_web)
        guardados += entregados
        for candidato in sin_confirmar:
            print(f"{id_registro(candidato)}: sin marcador confirmado en el grupo consultado")
    print(f"{len(partidos)} candidatos de CLUB, {guardados} marcadores entregados")
    return errores


async def abrir_navegador(pw):
    # Actions proporciona Chrome estable. En local se usa el Chromium de Playwright.
    return await pw.chromium.launch(channel=os.environ.get("FAB_CANAL_NAVEGADOR"))


async def main(comprobar=False):
    ritmo = os.environ.get("FAB_RITMO_CLUB", "general")
    ruta_agenda = os.environ.get("FAB_ESTADO_CLUB")
    agenda = AgendaClub(ruta_agenda) if ruta_agenda else None
    ahora = utc_now()
    ruta_pausa = os.environ.get("FAB_PAUSA_ARCHIVO")
    hasta = leer_pausa(Path(ruta_pausa)) if ruta_pausa else None
    if hasta and hasta > ahora:
        print(f"Consulta aplazada hasta {hasta.isoformat()}.")
        return
    if comprobar and agenda and agenda.atender_pausa(hasta, ahora) and ritmo == "rapido":
        ritmo = "reanudar"
        print("Pausa de la FAB cumplida. Se comprobarán los pendientes de CLUB en una sola ficha.")
    rapido = ritmo == "rapido"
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
        if ritmo in ("rapido", "reanudar") and not comprobar:
            raise ValueError("La recuperación rápida necesita los pendientes de esta ejecución.")
        partidos = api_club()["partidos"]
    if not isinstance(partidos, list):
        raise ValueError("Respuesta de CLUB sin lista de partidos")
    if comprobar and agenda is not None and not rapido and (partidos or ritmo == "general"):
        try:
            agenda.actualizar(api_club(agenda=True), ahora)
        except (OSError, ValueError) as error:
            print(f"No se pudo renovar la agenda rápida. Se usarán los pendientes recibidos. {error}")
    if rapido and agenda is not None:
        partidos = agenda.pendientes_rapidos(partidos, ahora, lista_completa=comprobar)
    if comprobar:
        print(f"{len(partidos)} partidos pendientes en CLUB")
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as salida:
                if partidos:
                    salida.write(f"ritmo={ritmo}\n")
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
    config = json.loads(Path(__file__).with_name("team_config.json").read_text(encoding="utf-8"))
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

        destino_web = os.environ.get("FAB_RECIBOS_PROVINCIA")
        recibos_web = [] if destino_web else None
        destino_ficha = os.environ.get("FAB_FICHA_PROVINCIAL")
        partidos_ficha = [] if destino_ficha else None
        destino_citas = os.environ.get("FAB_CITAS_FICHA")
        citas = [] if destino_citas else None
        try:
            carpeta_d1 = None
            if os.environ.get("FAB_D1_MARCADORES") == "1":
                if os.environ.get("RUNNER_TEMP"):
                    carpeta_d1 = Path(os.environ["RUNNER_TEMP"]) / "fab-d1-confirmados"
                else:
                    print("La entrega automática a D1 necesita el directorio temporal de Actions.")
            solo_ficha = ritmo in ("rapido", "reanudar") or os.environ.get("FAB_SOLO_VISIBLES") == "1"
            errores = await recuperar(partidos, config, leer, api_club, solo_ficha=solo_ficha,
                                      agenda=None if rapido else agenda, carpeta_d1=carpeta_d1, recibos_web=recibos_web,
                                      partidos_ficha=partidos_ficha, citas_ficha=citas)
            for error in errores:
                if isinstance(error, FuenteRestringida):
                    raise error
        except Exception as error:
            if isinstance(error, FuenteRestringida):
                registrar_restriccion(error.retry_after, diagnostico=error.diagnostico)
            if agenda is not None:
                agenda.interrumpir_rapidos()
            raise
        finally:
            if recibos_web:
                with Path(destino_web).open("x", encoding="utf-8") as salida:
                    json.dump({"temporada": config["season"], "recibos": recibos_web}, salida, ensure_ascii=False)
                if github_output := os.environ.get("GITHUB_OUTPUT"):
                    with open(github_output, "a", encoding="utf-8") as salida:
                        salida.write("recibos_web=true\n")
    if errores:
        raise RuntimeError("\n".join(map(str, errores)))
    if citas and len(citas) <= 500:
        with Path(destino_citas).open("x", encoding="utf-8") as salida:
            json.dump({"temporada": config["season"], "citas": citas}, salida)
        print(f"Agenda de ADESA para cotejo: {len(citas)} citas, {sum('hora' in c for c in citas)} con hora.")
    if partidos_ficha:
        lote = {"version": 1, "temporada": config["season"], "fuente": config["club_results_url"], "partidos": partidos_ficha}
        datos = json.dumps(lote, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(partidos_ficha) > 5000 or len(datos) > 3 * 1024 * 1024:
            print("La ficha supera el tamaño admitido para los resultados provinciales.")
            return
        with Path(destino_ficha).open("xb") as archivo:
            archivo.write(datos)
        if github_output := os.environ.get("GITHUB_OUTPUT"):
            with open(github_output, "a", encoding="utf-8") as salida:
                salida.write("ficha_provincial=true\n")
        print(f"{len(partidos_ficha)} marcadores de otros equipos en la ficha consultada.")


if __name__ == "__main__":
    argumentos = argparse.ArgumentParser(description=__doc__)
    argumentos.add_argument("--comprobar", action="store_true", help="Sólo leer los candidatos de CLUB")
    try:
        asyncio.run(main(argumentos.parse_args().comprobar))
    except Exception as error:
        sys.exit(f"Recuperación de marcadores incompleta: {error}")
