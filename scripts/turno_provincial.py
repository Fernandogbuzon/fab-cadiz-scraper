"""Turno rápido de Cádiz sobre la edición SQLite publicada, sin depender de CENTRAL."""
import argparse
import asyncio
from collections import defaultdict
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import unquote

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agenda_club import AgendaClub, HORA
from fab_navegacion import FuenteRestringida
from pausa_fab import leer_pausa, registrar_restriccion
from scraper_common import fecha_iso, marcador_confirmado, slugify
from scraper_schedule import ACTIVE_STATES, MADRID, kickoff_at, parse_timestamp, pending_matches, utc_now
from scripts.publicar_temporada_web import publicar_confirmados, restaurar
from scripts.temporada_provincial import texto_federativo, url_oficial


def acceso(agenda, pausa, ahora):
    hasta = leer_pausa(pausa)
    if hasta and hasta > ahora:
        return "pausa_vigente"
    a = AgendaClub(agenda)
    t = ahora.timestamp()
    if (not 0 <= t - a.leida <= 16 * HORA or not 0 <= t - a.ficha_ok <= 7 * 24 * HORA
            or any(fin and a.ficha_ok <= fin.timestamp() for fin in (hasta, a.pausa_atendida))):
        return "sin_acceso_acreditado"
    return "preparado"


def leer_intentos(ruta, ahora):
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(datos, dict):
        raise ValueError("Caché de intentos provinciales inválida.")
    recientes = {}
    for clave, intento in datos.items():
        if not isinstance(intento, dict) or set(intento) != {"ultimo", "intentos"}:
            raise ValueError("Intento provincial inválido.")
        ultimo = parse_timestamp(intento["ultimo"])
        if ultimo is None or type(intento["intentos"]) is not int or intento["intentos"] < 0:
            raise ValueError("Fecha o contador de intentos inválido.")
        if ultimo >= ahora - timedelta(days=3):
            recientes[clave] = intento
    return recientes


def guardar_intentos(ruta, intentos):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=ruta.parent, delete=False) as salida:
        temporal = Path(salida.name)
        json.dump(intentos, salida, separators=(",", ":"))
    try:
        temporal.replace(ruta)
    finally:
        temporal.unlink(missing_ok=True)


def fuentes(db, configuracion):
    # La URL de un grupo recorrido anteriormente es explícita. Los grupos heredados
    # de CENTRAL sin URL sólo pueden usar una correspondencia única de competición.
    urls = defaultdict(set)
    for url in configuracion["competitions"]:
        oficial = url_oficial(url, "delegacion-competicion")
        urls[slugify(unquote(oficial.rsplit("/", 1)[-1]))].add(oficial)
    for nombre, url in db.execute("SELECT DISTINCT competicion,url FROM grupos WHERE url IS NOT NULL"):
        urls[slugify(nombre)].add(url_oficial(url, "delegacion-competicion"))
    return urls


def programar(db, config, intentos, ahora):
    urls = fuentes(db, config)
    hoy = ahora.astimezone(MADRID)
    ayer = (hoy.date() - timedelta(days=1)).isoformat()
    # La ventana compartida puede incluir encuentros cuyo saque fue anteayer.
    inicio = (hoy - timedelta(hours=config["retry_window_hours"] + config["match_duration_hours"],
                              days=1)).date().isoformat()
    filas = db.execute("""SELECT * FROM partidos WHERE es_resultado=0 AND fecha_iso BETWEEN ? AND ?
                          ORDER BY group_id,id""", (inicio, hoy.date().isoformat()))
    partidos = []
    for fila in filas:
        p = dict(fila)
        if p["estado"] not in ACTIVE_STATES:
            continue
        opciones = urls[slugify(p["competicion"])]
        if p["url"]:
            p["fuente"] = url_oficial(p["url"], "delegacion-competicion")
        elif len(opciones) == 1:
            p["fuente"] = next(iter(opciones))
            if slugify(unquote(p["fuente"].rsplit("/", 1)[-1])) != slugify(p["competicion"]):
                continue
        else:
            continue
        if not all(p[c].strip() for c in ("competicion", "categoria", "fase", "grupo", "jornada", "local", "visitante")):
            continue
        p["es_resultado"] = False  # SQLite devuelve 0/1; el contrato compartido exige un booleano.
        partidos.append(p)
    historial = {p["match_key"]: intentos[p["id"]] for p in partidos if p["id"] in intentos}
    con_hora = pending_matches(partidos, historial, dict(config, watch_all_clubs=True), ahora)
    sin_hora = []
    if 9 <= hoy.hour < 21:
        for p in partidos:
            if p["hora"].strip() or p["fecha_iso"] != ayer:
                continue
            intento = intentos.get(p["id"], {})
            numero = intento.get("intentos", 0) + 1
            ultimo = parse_timestamp(intento.get("ultimo"))
            if numero <= config["max_retry_attempts"] and (not ultimo or ahora >= ultimo + timedelta(hours=4)):
                sin_hora.append(dict(p, intento=numero, next_check_at=ultimo, dt_inicio=None))
    grupos = defaultdict(list)
    for p in con_hora + sin_hora:
        grupos[p["group_id"]].append(p)

    def prioridad(id_grupo):
        # El siguiente vencimiento más antiguo gana entre grupos con hora. Tras una
        # consulta, sus partidos pasan al final de la cola de los que ya esperaban.
        citas = grupos[id_grupo]
        con_horario = [p["next_check_at"] for p in citas if p["dt_inicio"] is not None]
        if con_horario:
            return (0, min(con_horario).timestamp(), id_grupo)
        return (1, min(p["next_check_at"].timestamp() if p["next_check_at"] else 0 for p in citas), id_grupo)

    elegidos = sorted(grupos, key=prioridad)[:2]
    return len(con_hora) + len(sin_hora), [grupos[g] for g in elegidos]


def identidad(p):
    return fecha_iso(p["fecha"]), *(texto_federativo(p[c]) for c in ("local", "visitante"))


def confirmar(db, candidatos, filas, ahora, duracion):
    por_cruce = defaultdict(list)
    for fila in filas:
        por_cruce[identidad(fila)].append(fila)
    locales = defaultdict(int)
    for fila in db.execute("SELECT fecha,local,visitante FROM encuentros WHERE group_id=?", (candidatos[0]["group_id"],)):
        locales[identidad(fila)] += 1
    total = 0
    hoy = ahora.astimezone(MADRID).date().isoformat()
    for p in candidatos:
        clave = identidad(p)
        coincidencias = por_cruce[clave]
        if not all(clave) or locales[clave] != 1 or len(coincidencias) != 1:
            continue
        fila = coincidencias[0]
        if texto_federativo(fila["jornada"]) != texto_federativo(p["jornada"]) or not marcador_confirmado(fila):
            continue
        inicio = kickoff_at(fila)
        if (fila["hora"].strip() and inicio is None or inicio and inicio + duracion > ahora
                or inicio is None and clave[0] >= hoy):
            continue
        total += db.execute("""UPDATE encuentros SET marcador_local=?,marcador_visitante=?,origen_marcador='fab',
                               estado='finalizado',url_marcador=?
                               WHERE id=? AND group_id=? AND origen_marcador IS NULL""",
                            (fila["marcador_local"], fila["marcador_visitante"], p["fuente"], p["id"], p["group_id"])).rowcount
    return total


async def consultar_grupos(db, grupos, leer, intentos, ruta_intentos, reloj, duracion):
    cambios = 0
    for citas in grupos:
        grupo = citas[0]
        ahora = reloj()
        # Se conserva el instante incluso si falla la navegación o se cancela el proceso.
        for p in citas:
            intentos[p["id"]] = {"intentos": p["intento"] - 1, "ultimo": ahora.isoformat()}
        guardar_intentos(ruta_intentos, intentos)
        filas = await leer(grupo["fuente"], grupo["categoria"], grupo["fase"], grupo["grupo"])
        if not filas:
            raise ValueError("El calendario consultado no contiene encuentros.")
        cambios += confirmar(db, citas, filas, reloj(), duracion)
        for p in citas:
            intentos[p["id"]]["intentos"] = p["intento"]
        guardar_intentos(ruta_intentos, intentos)
    return cambios


async def leer_turno(db, grupos, intentos, ruta, reloj, duracion):
    from marcadores_club import abrir_navegador, leer_grupo
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        navegador = await abrir_navegador(pw)
        try:
            pagina = await navegador.new_page(locale="es-ES", timezone_id="Europe/Madrid")
            pagina.set_default_timeout(15_000)

            async def leer(url, categoria, fase, grupo):
                filas = await leer_grupo(pagina, url, categoria, fase, grupo)
                if url_oficial(pagina.url, "delegacion-competicion") != url:
                    raise ValueError("URL final de competición diferente.")
                return filas

            return await consultar_grupos(db, grupos, leer, intentos, ruta, reloj, duracion)
        finally:
            await navegador.close()


def salida(**valores):
    if ruta := os.environ.get("GITHUB_OUTPUT"):
        with open(ruta, "a", encoding="utf-8") as salida_gh:
            for clave, valor in valores.items():
                salida_gh.write(f"{clave}={str(valor).lower()}\n")
    print(" ".join(f"{k}={str(v).lower()}" for k, v in valores.items()))


def turno(args, *, reloj=utc_now, lector=leer_turno, config=None):
    if config is None:
        config = json.loads((Path(__file__).resolve().parents[1] / "team_config.json").read_text(encoding="utf-8"))
    if config["season"] != args.temporada:
        raise ValueError("La temporada solicitada difiere de la configuración activa.")
    ahora = reloj()
    intentos = leer_intentos(args.intentos, ahora)
    with TemporaryDirectory() as tmp:
        base = args.base if args.operacion == "consultar" and args.base else Path(tmp) / "provincial.sqlite"
        anteriores = restaurar(args.datos, base, args.temporada)
        with closing(sqlite3.connect(base)) as db:
            db.row_factory = sqlite3.Row
            num, grupos = programar(db, config, intentos, ahora)
            motivo = acceso(args.agenda, args.pausa, reloj())
            if motivo == "preparado" and not grupos:
                motivo = "sin_pendientes"
            salida(num=num, pendientes=motivo == "preparado", motivo=motivo)
            if args.operacion == "comprobar":
                return 0
            nuevos = 0
            if motivo == "preparado":
                try:
                    with db:
                        cambios = asyncio.run(lector(db, grupos, intentos, args.intentos, reloj,
                                                     timedelta(hours=config["match_duration_hours"])))
                except FuenteRestringida as error:
                    print(str(error))
                    os.environ["FAB_PAUSA_ARCHIVO"] = str(args.pausa)
                    registrar_restriccion(error.retry_after, diagnostico=error.diagnostico)
                    salida(nuevos=0, datos_cambiados=False, fuente_restringida=True)
                    return 1
                if cambios:
                    nuevos = publicar_confirmados(args.datos, base, args.temporada) - anteriores
            salida(nuevos=nuevos, datos_cambiados=nuevos > 0, fuente_restringida=False)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operacion", choices=("comprobar", "consultar"))
    parser.add_argument("--datos", type=Path, required=True)
    parser.add_argument("--temporada", required=True)
    parser.add_argument("--agenda", type=Path, required=True)
    parser.add_argument("--intentos", type=Path, required=True)
    parser.add_argument("--pausa", type=Path, default=Path(os.environ.get("FAB_PAUSA_ARCHIVO", ".fab-pausa.json")))
    parser.add_argument("--base", type=Path, help="ruta nueva para la captura de consulta")
    args = parser.parse_args()
    return turno(args)


if __name__ == "__main__":
    sys.exit(main())
