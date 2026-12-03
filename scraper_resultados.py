#!/usr/bin/env python3
"""
Scraper Rápido de Resultados (reutilizable)
==========================================
Detecta partidos del equipo configurado en team_config.json que deberían
haber terminado (hora inicio + duración) pero aún no tienen resultado,
y scrapea SOLO esos grupos específicos.

Primera consulta: hora programada + duración. Reintentos rápidos al principio
y espaciados después, compartidos con scraper_precheck.py. Los fallos técnicos
no consumen intentos y agotar el presupuesto nunca implica un aplazamiento.
Estado persistente en Supabase; JSON solo para ejecuciones locales sin CI.

Uso:
  python scraper_resultados.py                # Una pasada (scraping)
  python scraper_resultados.py --check        # Solo mostrar pendientes (sin navegador)
  python scraper_resultados.py --headless     # Intentar headless
  python scraper_resultados.py --reset        # Limpiar estado de intentos
"""

import asyncio
import json
import sys
import os
import argparse
import random
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlsplit

from dotenv import load_dotenv
from scraper_config import cargar_config
from scraper_common import (
    build_lookup_key, extraer_partidos_pagina, fecha_iso, jornada_compatible,
    marcador_confirmado, parse_fecha_hora, slugify as _shared_slugify,
)
from scraper_schedule import MADRID, pending_matches, utc_now
from scraper_precheck import load_context

# Cargar .env
load_dotenv(Path(__file__).parent / ".env")

# ─── Supabase ────────────────────────────────────────────────────────────────

_supabase_client = None

def get_supabase():
    """Usa el proyecto CENTRAL de competiciones."""
    global _supabase_client
    if _supabase_client is not None:
        return _supabase_client
    url = (os.environ.get("CENTRAL_SUPABASE_URL") or os.environ.get("SUPABASE_URL") or "")
    key = (os.environ.get("CENTRAL_SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY") or "")
    # Garantizar str puro (httpx rechaza bytes como header value)
    if isinstance(url, bytes):
        url = url.decode("utf-8")
    if isinstance(key, bytes):
        key = key.decode("utf-8")
    url = url.strip()
    key = key.strip()
    if not url or not key:
        return None
    try:
        from supabase import create_client
        _supabase_client = create_client(url, key)
        return _supabase_client
    except Exception as e:
        logger.error(f"Error conectando Supabase: {e}")
        return None

# ─── Configuracion (desde team_config.json) ─────────────────────────────

SCRIPT_DIR = Path(__file__).parent
_CFG = cargar_config()
TEAM_NAME = _CFG["team_name"]
TEAM_SLUG = _CFG["team_slug"]
DURACION_PARTIDO_HORAS = _CFG.get("match_duration_hours", 1)
MAX_INTENTOS = _CFG.get("max_retry_attempts", 11)
RETRY_INTERVAL_MIN = _CFG.get("retry_interval_minutes", 10)
# Si True, monitoriza partidos de TODOS los clubes (no solo TEAM_NAME).
# Útil cuando el scraper gestiona múltiples clubes a la vez.
WATCH_ALL_CLUBS = _CFG.get("watch_all_clubs", False)

LOG_DIR = SCRIPT_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)

# Fichero de estado de intentos (persiste entre ejecuciones de CI)
INTENTOS_FILE = SCRIPT_DIR / "intentos_resultados.json"

# ASP.NET dropdown names
DDL_CATEGORIAS = "ctl00$ctl00$contenedor_informacion$contenedor_informacion_con_lateral$DDLCategorias"
DDL_FASES = "ctl00$ctl00$contenedor_informacion$contenedor_informacion_con_lateral$DDLFases"
DDL_GRUPOS = "ctl00$ctl00$contenedor_informacion$contenedor_informacion_con_lateral$DDLGrupos"

SEL_CAT = f"select[name='{DDL_CATEGORIAS}']"
SEL_FASE = f"select[name='{DDL_FASES}']"
SEL_GRUPO = f"select[name='{DDL_GRUPOS}']"

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) Gecko/20100101 Firefox/122.0",
]

# Fix Windows console encoding
if sys.platform == 'win32':
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "scraper_resultados.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)


# ─── Estado de intentos (respaldado en Supabase scraper_retries) ─────────────

_intentos_iniciales: dict = {}


def guardar_intentos(intentos: dict, resueltos: set[str] | None = None):
    """Write changed retries and remove resolved ones, including an empty state.

    A CI persistence failure must fail the run: an ephemeral JSON fallback would
    silently reset the budget on the next runner.
    """
    sb = get_supabase()
    eliminados = (set(_intentos_iniciales) - set(intentos)) | (resueltos or set())
    if sb:
        rows = [
            {"match_key": mk, "intento": info.get("intentos", 1), "ultimo": info.get("ultimo")}
            for mk, info in intentos.items()
            if info != _intentos_iniciales.get(mk) and mk not in eliminados
        ]
        try:
            for i in range(0, len(rows), 100):
                sb.table("scraper_retries").upsert(rows[i:i + 100], on_conflict="match_key", returning="minimal").execute()
            keys = sorted(eliminados)
            for i in range(0, len(keys), 50):
                sb.table("scraper_retries").delete().in_("match_key", keys[i:i + 50]).execute()
            return
        except Exception as e:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                raise RuntimeError("No se pudo persistir el estado de reintentos") from e
            logger.warning(f"  ⚠️ No se pudo guardar scraper_retries en DB: {e}. Usando JSON local.")
    elif os.environ.get("GITHUB_ACTIONS") == "true":
        raise RuntimeError("Supabase no disponible para persistir reintentos")
    INTENTOS_FILE.write_text(json.dumps(intentos, ensure_ascii=False, indent=2), encoding="utf-8")


def resetear_intentos():
    """Limpia todos los reintentos (DB y JSON local)."""
    sb = get_supabase()
    if sb:
        try:
            sb.table("scraper_retries").delete().neq("match_key", "").execute()
            logger.info("  🗄️  scraper_retries reseteado en DB")
        except Exception as e:
            logger.warning(f"  ⚠️ No se pudo resetear DB: {e}")
    if INTENTOS_FILE.exists():
        INTENTOS_FILE.unlink()
    logger.info("Intentos reseteados")


# ─── Utilidades ──────────────────────────────────────────────────────────────

def parse_fecha(fecha_str: str, hora_str: str) -> datetime:
    return parse_fecha_hora(fecha_str, hora_str)


def slugify(text: str) -> str:
    return _shared_slugify(text)


async def pausa(lo: float = 0.5, hi: float = 1.5):
    await asyncio.sleep(random.uniform(lo, hi))


# ─── Detectar partidos pendientes ────────────────────────────────────────────

def buscar_partidos_pendientes() -> list[dict]:
    """Use the exact same query, state and policy as the lightweight precheck."""
    global _intentos_iniciales
    matches, intentos = load_context(_CFG)
    if os.environ.get("GITHUB_ACTIONS") != "true" and INTENTOS_FILE.exists():
        # Local recovery after a failed DB write; DB remains authoritative in CI.
        local = json.loads(INTENTOS_FILE.read_text(encoding="utf-8"))
        from scraper_schedule import parse_timestamp
        for key, info in local.items():
            local_time = parse_timestamp(info.get("ultimo"))
            db_time = parse_timestamp(intentos.get(key, {}).get("ultimo"))
            if local_time and (not db_time or local_time > db_time):
                intentos[key] = info
    _intentos_iniciales = {key: dict(info) for key, info in intentos.items()}
    pendientes = pending_matches(matches, intentos, _CFG)
    for m in pendientes:
        cg = m.get("comp_groups", {}) or {}
        cc = cg.get("comp_categories", {}) or {}
        comp = cc.get("competitions", {}) or {}
        m.update({
            "comp_url": comp.get("url", ""),
            "comp_slug": comp.get("slug", ""),
            "cat_carpeta": cc.get("slug", ""),
            "fase_carpeta": cg.get("phase", ""),
            "grupo_carpeta": cg.get("name", ""),
        })
    logger.info(f"Supabase: {len(matches)} candidatos recientes; {len(pendientes)} consultas vencidas")
    return pendientes


def agrupar_por_grupo(pendientes: list[dict]) -> dict[str, list[dict]]:
    grupos = {}
    for p in pendientes:
        key = f"{p['comp_slug']}|{p['cat_carpeta']}|{p['grupo_carpeta']}|{p['fase_carpeta']}"
        grupos.setdefault(key, []).append(p)
    return grupos


# ─── Browser helpers ─────────────────────────────────────────────────────────

async def crear_browser(headless: bool = False):
    from playwright.async_api import async_playwright
    from playwright_stealth import Stealth

    pw = await async_playwright().start()
    browser = await pw.chromium.launch(
        headless=headless,
        args=["--no-sandbox", "--disable-setuid-sandbox",
              "--disable-blink-features=AutomationControlled",
              "--disable-dev-shm-usage"],
    )
    stealth = Stealth()
    context = await browser.new_context(
        user_agent=random.choice(USER_AGENTS),
        viewport={"width": 1366, "height": 768},
        locale="es-ES",
        timezone_id="Europe/Madrid",
        extra_http_headers={"Accept-Language": "es-ES,es;q=0.9"},
    )
    await stealth.apply_stealth_async(context)
    page = await context.new_page()
    return pw, browser, context, page


async def esperar_pagina(page, timeout: int = 60000) -> bool:
    try:
        await page.wait_for_selector(SEL_CAT, timeout=timeout, state="visible")
        await asyncio.sleep(0.5)  # Pequeña pausa adicional para asegurar estabilidad
        return True
    except Exception:
        try:
            title = await page.title()
            if "moment" in title.lower() or "momento" in title.lower():
                logger.info("  CF challenge, esperando...")
                try:
                    await page.wait_for_selector(SEL_CAT, timeout=120000, state="visible")
                    await asyncio.sleep(1.0)  # Pausa adicional tras resolver CF
                    return True
                except Exception:
                    return False
        except Exception:
            pass
        return False


async def esperar_dropdown_con_opciones(page, selector: str, timeout: int = 15000) -> bool:
    """Espera a que un dropdown tenga al menos una opción con valor cargada."""
    try:
        selector_escaped = selector.replace("'", "\\'")
        await page.wait_for_function(
            f"""() => {{
                const sel = document.querySelector('{selector_escaped}');
                return sel && Array.from(sel.options).some(o => o.value && o.value.trim() !== '');
            }}""",
            timeout=timeout,
        )
        return True
    except Exception:
        return False


async def obtener_opciones(page, selector: str) -> list[dict]:
    return await page.eval_on_selector_all(
        selector + " option",
        "opts => opts.map(o => ({value: o.value, text: o.textContent.trim().replace(/\\s+/g, ' ')}))",
    )


async def seleccionar_dropdown(page, selector: str, ddl_name: str, value: str, max_retries: int = 3):
    for intento in range(max_retries):
        try:
            await page.evaluate("() => { window.__cFRLUnblockHandlers = true; }")
            
            # Esperar a que el selector esté disponible
            await page.wait_for_selector(selector, timeout=10000, state="visible")
            if await page.locator(selector).input_value() == value:
                return True
            
            # Intentar selección con navegación
            try:
                async with page.expect_navigation(wait_until="load", timeout=90000):
                    await page.select_option(selector, value)
                await asyncio.sleep(0.3)
            except Exception as nav_error:
                # La navegación puede fallar si es muy rápida o no hay cambio real
                logger.debug(f"  Navigation event timeout (puede ser normal): {nav_error}")
                await asyncio.sleep(0.8)

            # Verificar que la página esté lista
            ok = await esperar_pagina(page, timeout=90000)
            if ok and await page.locator(selector).input_value() == value:
                await pausa(0.5, 1.2)
                return True

            if intento < max_retries - 1:
                logger.warning(f"  Intento {intento + 1}/{max_retries} falló para {ddl_name}, reintentando...")
                await asyncio.sleep(2.0)

        except Exception as e:
            if intento < max_retries - 1:
                logger.warning(f"  Error en intento {intento + 1}/{max_retries}: {e}")
                await asyncio.sleep(2.0)
            else:
                logger.error(f"  Error crítico tras {max_retries} intentos: {e}")
    
    return False


# ─── Match dropdown to folder ───────────────────────────────────────────────

def match_opcion_a_carpeta(opciones: list[dict], carpeta: str) -> Optional[str]:
    """Devuelve la única opción que conserva la etiqueta del calendario almacenado."""
    etiqueta = slugify(carpeta)
    if not etiqueta:
        return None
    candidatas = [opt["value"] for opt in opciones if opt["value"] and slugify(opt["text"]) == etiqueta]
    return candidatas[0] if len(candidatas) == 1 else None


def misma_competicion(url_actual: str, url_esperada: str) -> bool:
    actual, esperada = urlsplit(url_actual), urlsplit(url_esperada)
    return (actual.scheme == esperada.scheme and actual.netloc == esperada.netloc
            and unquote(actual.path).rstrip("/") == unquote(esperada.path).rstrip("/"))


# ─── Scraping dirigido de un grupo ──────────────────────────────────────────

async def scrape_grupo(page, comp_url, cat_carpeta, fase_carpeta, grupo_carpeta) -> list[dict]:
    if not misma_competicion(page.url, comp_url):
        logger.info(f"  Navegando a: {comp_url}")
        await page.goto(comp_url, wait_until="domcontentloaded", timeout=60000)
        if not await esperar_pagina(page, timeout=60000) or not misma_competicion(page.url, comp_url):
            logger.error("  No se pudo cargar la competición solicitada")
            return []
        await esperar_dropdown_con_opciones(page, SEL_CAT)
        await pausa(0.5, 1.0)

    # Categoria
    cats = await obtener_opciones(page, SEL_CAT)
    cats = [c for c in cats if c["value"]]
    cat_value = match_opcion_a_carpeta(cats, cat_carpeta)
    if not cat_value:
        logger.error(f"  Categoria '{cat_carpeta}' no encontrada")
        return []

    logger.info(f"  Categoria: {cat_carpeta}")
    if not await seleccionar_dropdown(page, SEL_CAT, DDL_CATEGORIAS, cat_value, max_retries=3):
        logger.error(f"  No se pudo cambiar a categoría {cat_carpeta} tras múltiples intentos")
        return []
    await esperar_dropdown_con_opciones(page, SEL_FASE)

    # Fase
    fases = await obtener_opciones(page, SEL_FASE)
    fases = [f for f in fases if f["value"]]
    fase_value = match_opcion_a_carpeta(fases, fase_carpeta)
    if not fase_value:
        opciones_disp = [f["text"] for f in fases]
        logger.error(f"  Fase '{fase_carpeta}' no encontrada. Opciones disponibles: {opciones_disp}")
        return []

    logger.info(f"  Fase: {fase_carpeta}")
    if not await seleccionar_dropdown(page, SEL_FASE, DDL_FASES, fase_value, max_retries=2):
        logger.warning(f"  No se pudo cambiar a fase {fase_carpeta}")
        return []
    await esperar_dropdown_con_opciones(page, SEL_GRUPO)

    # Grupo
    grupos = await obtener_opciones(page, SEL_GRUPO)
    grupos = [g for g in grupos if g["value"]]
    grupo_value = match_opcion_a_carpeta(grupos, grupo_carpeta)
    if not grupo_value:
        logger.error(f"  Grupo '{grupo_carpeta}' no encontrado")
        return []

    logger.info(f"  Grupo: {grupo_carpeta}")
    if not await seleccionar_dropdown(page, SEL_GRUPO, DDL_GRUPOS, grupo_value, max_retries=2):
        logger.warning(f"  No se pudo cambiar a grupo {grupo_carpeta}")
        return []

    # Tab calendario
    try:
        cal_tab = page.locator("#calendario-tab")
        if await cal_tab.count() > 0:
            aria = await cal_tab.get_attribute("aria-selected")
            if aria != "true":
                await cal_tab.click()
                await pausa(0.5, 1.0)
    except Exception:
        pass

    partidos = await extraer_partidos_pagina(page)
    logger.info(f"  Extraidos {len(partidos)} partidos del grupo")
    return partidos


async def scrape_otros_grupos_en_fase(
    page, comp_url: str, cat_carpeta: str, fase_carpeta: str, grupo_excluir: str,
    cache: dict | None = None,
) -> list[dict]:
    """
    Escanea TODOS los grupos de una fase/categoría y devuelve la lista combinada de partidos.
    Útil cuando el group_id en DB no coincide con el grupo web real del partido.

    `cache` (dict por ejecución, clave=(comp_url,cat,fase)): escanea la fase UNA sola vez por
    ejecución. Evita el blow-up N×G de postbacks cuando varios partidos sin resultado caen en
    la misma fase (cada postback puede tardar ~90s y reventar el límite de 12 min del job CI).
    `grupo_excluir` se conserva por compatibilidad de firma; ya no se excluye ningún grupo para
    que la caché cubra la fase completa (correcto para cualquier partido de la fase).
    """
    cache_key = (comp_url, cat_carpeta, fase_carpeta)
    if cache is not None and cache_key in cache:
        logger.info(f"  ♻️  Fase '{fase_carpeta}' ya escaneada en esta ejecución (caché)")
        return cache[cache_key]
    all_partidos: list[dict] = []
    if not misma_competicion(page.url, comp_url):
        await page.goto(comp_url, wait_until="domcontentloaded", timeout=60000)
        if not await esperar_pagina(page, timeout=60000) or not misma_competicion(page.url, comp_url):
            raise RuntimeError("No se pudo leer la fase para buscar grupos alternativos")
        await esperar_dropdown_con_opciones(page, SEL_CAT)
        await pausa(0.5, 1.0)

    cats = await obtener_opciones(page, SEL_CAT)
    cats = [c for c in cats if c["value"]]
    cat_value = match_opcion_a_carpeta(cats, cat_carpeta)
    if not cat_value:
        raise RuntimeError("No se pudo leer la fase para buscar grupos alternativos")
    if not await seleccionar_dropdown(page, SEL_CAT, DDL_CATEGORIAS, cat_value, max_retries=2):
        raise RuntimeError("No se pudo leer la fase para buscar grupos alternativos")
    await esperar_dropdown_con_opciones(page, SEL_FASE)

    fases = await obtener_opciones(page, SEL_FASE)
    fases = [f for f in fases if f["value"]]
    fase_value = match_opcion_a_carpeta(fases, fase_carpeta)
    if not fase_value:
        raise RuntimeError("No se pudo leer la fase para buscar grupos alternativos")
    if not await seleccionar_dropdown(page, SEL_FASE, DDL_FASES, fase_value, max_retries=2):
        raise RuntimeError("No se pudo leer la fase para buscar grupos alternativos")
    await esperar_dropdown_con_opciones(page, SEL_GRUPO)

    grupos = await obtener_opciones(page, SEL_GRUPO)
    grupos = [g for g in grupos if g["value"]]

    if not grupos:
        raise RuntimeError("La fase no contiene grupos legibles")

    for grupo_opt in grupos:
        logger.info(f"  🔍 Grupo de la fase: '{grupo_opt['text']}'")
        if not await seleccionar_dropdown(page, SEL_GRUPO, DDL_GRUPOS, grupo_opt["value"], max_retries=2):
            raise RuntimeError("No se pudo seleccionar un grupo alternativo")
        try:
            cal_tab = page.locator("#calendario-tab")
            if await cal_tab.count() > 0:
                aria = await cal_tab.get_attribute("aria-selected")
                if aria != "true":
                    await cal_tab.click()
                    await pausa(0.5, 1.0)
        except Exception:
            pass
        partidos = await extraer_partidos_pagina(page)
        logger.info(f"    {len(partidos)} partidos en '{grupo_opt['text']}'")
        all_partidos.extend(partidos)

    if cache is not None:
        cache[cache_key] = all_partidos
    return all_partidos



def actualizar_supabase_resultados(partidos_web: list[dict], group_id: str = None,
                                   competition_id: str = None, esperado: dict | None = None) -> set[str]:
    """Guarda marcadores confirmados de encuentros identificados por fecha, equipos y jornada."""
    sb = get_supabase()
    if not sb:
        raise RuntimeError("Supabase no disponible para guardar resultados")
    if not group_id and not competition_id:
        raise ValueError("Los resultados deben acotarse a un grupo o competición")

    con_resultado = [p for p in partidos_web if marcador_confirmado(p)]
    if not con_resultado:
        return set()

    # Incluso la fila que queda al otro lado del límite de PostgREST puede hacer ambiguo el cruce.
    db_lookup: dict[str, list[dict]] = {}
    offset = 0
    try:
        while True:
            query = sb.table("matches").select(
                "match_key,fecha,local,visitante,jornada,es_resultado,group_id,competition_id,hora,pabellon",
                count="exact",
            )
            if group_id:
                query = query.eq("group_id", group_id)
            else:
                query = query.eq("competition_id", competition_id)
                if esperado:
                    query = query.eq("fecha_iso", fecha_iso(esperado["fecha"]))
            page = query.order("match_key").range(offset, offset + 499).execute()
            for row in page.data:
                key = build_lookup_key(row["fecha"], row["local"], row["visitante"])
                db_lookup.setdefault(key, []).append(row)
            offset += len(page.data)
            if not page.data or (page.count is not None and offset >= page.count):
                break
    except Exception as e:
        raise RuntimeError("No se pudieron leer los partidos para guardar resultados") from e

    pendientes = {}
    conflictos = set()
    actualizados: set[str] = set()
    ts = utc_now().isoformat()
    for pw in con_resultado:
        fecha = pw.get("fecha", "")
        loc, vis = pw.get("local", ""), pw.get("visitante", "")
        if not fecha_iso(fecha) or not slugify(loc) or not slugify(vis) or slugify(loc) == slugify(vis):
            continue
        key = build_lookup_key(fecha, loc, vis)
        candidatos = [m for m in db_lookup.get(key, []) if jornada_compatible(m, pw)]
        if len(candidatos) != 1:
            logger.warning(f"Sin cruce único: {fecha} {loc} vs {vis}")
            continue
        partido = candidatos[0]
        pid = partido["match_key"]
        if partido["es_resultado"] or (esperado and pid != esperado["pid"]):
            continue
        ml, mv = pw["marcador_local"], pw["marcador_visitante"]
        if slugify(loc) == slugify(partido["visitante"]):
            ml, mv = mv, ml
        if pid in pendientes:
            anterior = pendientes[pid]
            if (ml, mv) != (anterior["marcador_local"], anterior["marcador_visitante"]):
                conflictos.add(pid)
            continue
        pendientes[pid] = {
            "match_key": pid,
            # PostgreSQL valida los campos obligatorios antes de resolver ON CONFLICT.
            "group_id": partido["group_id"],
            "competition_id": partido["competition_id"],
            "fecha": partido["fecha"],
            "local": partido["local"],
            "visitante": partido["visitante"],
            "marcador_local": ml,
            "marcador_visitante": mv,
            "es_resultado": True,
            "estado": "finalizado",
            "hora": pw.get("hora") or partido.get("hora", ""),
            "pabellon": pw.get("pabellon") or partido.get("pabellon", ""),
            "updated_at": ts,
        }

    if conflictos:
        logger.warning(f"Marcadores contradictorios en la FAB para {sorted(conflictos)}")
    updates = [row for pid, row in pendientes.items() if pid not in conflictos]
    # 4. Upsert en bloque (on_conflict=match_key)
    if updates:
        try:
            for i in range(0, len(updates), 100):
                batch = updates[i:i + 100]
                sb.table("matches").upsert(batch, on_conflict="match_key", returning="minimal").execute()
                actualizados.update(row["match_key"] for row in batch)
            logger.info(f"  🗄️  Supabase: {len(updates)} resultado(s) actualizados")
        except Exception as e:
            raise RuntimeError("No se pudieron persistir los resultados") from e

    if actualizados:
        logger.info(f"  🗄️  Supabase: {len(actualizados)} resultado(s) encontrados")
    return actualizados


def marcar_supabase_estado(match_key: str, estado: str):
    """Marca estado de un partido en Supabase (aplazado/esperando_resultado)."""
    sb = get_supabase()
    if not sb:
        return
    try:
        sb.table("matches").update({
            "estado": estado,
            "updated_at": utc_now().isoformat(),
        }).eq("match_key", match_key).execute()
    except Exception as e:
        logger.error(f"  Supabase marca estado error: {e}")


# ─── scraper_runs: registro de ejecuciones ───────────────────────────────────

def _run_comenzar() -> Optional[str]:
    """Registra el inicio de una ejecución en scraper_runs. Devuelve el run_id."""
    sb = get_supabase()
    if not sb:
        return None
    try:
        res = sb.table("scraper_runs").insert({
            "run_type": "results",
            "status": "running",
            "club_ids": [],
        }).execute()
        return res.data[0]["id"] if res.data else None
    except Exception as e:
        logger.warning(f"  ⚠️ No se pudo registrar scraper_run: {e}")
        return None


def _run_finalizar(run_id: Optional[str], status: str, grupos_scrapeados: int,
                   matches_actualizados: int, errors: list):
    """Actualiza el registro de ejecución al finalizar."""
    if not run_id:
        return
    sb = get_supabase()
    if not sb:
        return
    try:
        sb.table("scraper_runs").update({
            "status": status,
            "groups_scraped": grupos_scrapeados,
            "matches_upserted": matches_actualizados,
            "errors": errors,
            "finished_at": utc_now().isoformat(),
        }).eq("id", run_id).execute()
    except Exception as e:
        logger.warning(f"  ⚠️ No se pudo actualizar scraper_run: {e}")


# ─── Pipeline principal ──────────────────────────────────────────────────────

async def actualizar_resultados(headless: bool = False, check_only: bool = False) -> int:
    logger.info(f"SCRAPER RESULTADOS -- {TEAM_NAME} -- {utc_now().astimezone(MADRID):%d/%m/%Y %H:%M}")
    pendientes = buscar_partidos_pendientes()
    if not pendientes:
        logger.info("No hay consultas de resultados vencidas.")
        return 0
    if check_only:
        for match in pendientes:
            logger.info(f"  [{match['intento']}/{MAX_INTENTOS}] {match['local']} - {match['visitante']}")
        return 0

    # Each group is fetched once, ordered to reuse the current competition/category.
    grupos = agrupar_por_grupo(pendientes)
    intentos = {key: dict(info) for key, info in _intentos_iniciales.items()}
    resueltos: set[str] = set()
    run_errors: list[dict] = []
    grupos_scrapeados = 0
    otros_grupos_cache: dict = {}
    run_id = _run_comenzar()
    pw_inst = browser = None

    def registrar_consulta(match: dict, *, comprobado: bool):
        # Only a successful source read consumes the result-attempt budget.
        # Technical failures still persist a cooldown so the next run cannot spin.
        intentos[match['pid']] = {
            "intentos": match['intento'] if comprobado else match['intento'] - 1,
            "ultimo": utc_now().isoformat(),
        }

    try:
        pw_inst, browser, context, page = await crear_browser(headless=headless)
        for key, partidos_grupo in sorted(grupos.items()):
            first = partidos_grupo[0]
            comp_url = first['comp_url']
            logger.info(f"Grupo: {key}; {len(partidos_grupo)} consulta(s)")
            try:
                if not comp_url:
                    raise RuntimeError("Competición sin URL en Supabase")
                partidos_web = await scrape_grupo(
                    page, comp_url, first['cat_carpeta'], first['fase_carpeta'], first['grupo_carpeta']
                )
                if not partidos_web:
                    raise RuntimeError("El grupo no se pudo leer o no contiene partidos")
                grupos_scrapeados += 1
                confirmed = actualizar_supabase_resultados(partidos_web, group_id=first.get('group_id'),
                                                          competition_id=first.get('competition_id'))
                resueltos.update(confirmed)
                for match in partidos_grupo:
                    pid = match['pid']
                    if pid in resueltos:
                        intentos.pop(pid, None)
                        continue
                    # Search alternate groups only at the beginning and end of the
                    # budget, reusing a phase cache rather than scanning each retry.
                    web_match = [row for row in partidos_web
                                 if build_lookup_key(row.get('fecha', ''), row.get('local', ''), row.get('visitante', ''))
                                 == build_lookup_key(match['fecha'], match['local'], match['visitante'])]
                    if not web_match and match['intento'] in (1, MAX_INTENTOS):
                        alternatives = await scrape_otros_grupos_en_fase(
                            page, comp_url, match['cat_carpeta'], match['fase_carpeta'],
                            match['grupo_carpeta'], cache=otros_grupos_cache,
                        )
                        # Keep the date, not just team names: the same teams may
                        # meet repeatedly in one season.
                        clave = build_lookup_key(match["fecha"], match["local"], match["visitante"])
                        candidates = [
                            row for row in alternatives
                            if build_lookup_key(row["fecha"], row["local"], row["visitante"]) == clave
                        ]
                        confirmed = actualizar_supabase_resultados(
                            candidates, competition_id=match.get("competition_id"), esperado=match
                        ) if len(candidates) == 1 else set()
                        resueltos.update(confirmed)
                        if pid in confirmed:
                            intentos.pop(pid, None)
                            continue
                    registrar_consulta(match, comprobado=True)
                    if match['intento'] >= MAX_INTENTOS:
                        # A missing score says nothing about cancellation or postponement.
                        marcar_supabase_estado(pid, 'esperando_resultado')
                        logger.info(f"  Presupuesto agotado: {pid}; continúa en los dos scrapeos generales diarios")
                    else:
                        logger.info(f"  Sin resultado: {pid}; intento {match['intento']}/{MAX_INTENTOS}")
            except Exception as exc:
                logger.error(f"Error al consultar {key}: {exc}")
                run_errors.append({"grupo": key, "error": str(exc)})
                for match in partidos_grupo:
                    if match['pid'] not in resueltos:
                        registrar_consulta(match, comprobado=False)
                try:
                    await page.goto('about:blank')
                except Exception:
                    pass
    except Exception as exc:
        run_errors.append({"error": str(exc)})
        for match in pendientes:
            if match['pid'] not in resueltos:
                registrar_consulta(match, comprobado=False)
    finally:
        try:
            guardar_intentos(intentos, resueltos)
        except Exception as exc:
            run_errors.append({"error": str(exc)})
        try:
            if browser:
                await browser.close()
            if pw_inst:
                await pw_inst.stop()
        finally:
            _run_finalizar(run_id, 'failed' if run_errors else 'completed',
                           grupos_scrapeados, len(resueltos), run_errors)
    if run_errors:
        raise RuntimeError(f"Fallaron {len(run_errors)} operaciones; consulta los logs de la ejecución")
    logger.info(f"RESUMEN: {len(resueltos)} resultado(s) guardados; {len(grupos)} grupo(s)")
    return len(resueltos)

# ─── CLI ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description=f"Scraper rapido de resultados {TEAM_NAME} (max {MAX_INTENTOS} intentos)"
    )
    parser.add_argument("--check", action="store_true",
                        help="Solo mostrar pendientes (sin scraping)")
    parser.add_argument("--headless", action="store_true",
                        help="Modo headless")
    parser.add_argument("--reset", action="store_true",
                        help="Limpiar estado de intentos")
    args = parser.parse_args()

    if args.reset:
        resetear_intentos()
        return

    try:
        n = asyncio.run(actualizar_resultados(headless=args.headless, check_only=args.check))
    except Exception as e:
        logger.error(f"Fallo no controlado en scraper_resultados: {e}", exc_info=True)
        print("RESULT_COUNT=0")
        sys.exit(1)
    # Señal legible por CI: nº de resultados actualizados (0 en --check o sin novedades).
    print(f"RESULT_COUNT={n or 0}")
    sys.exit(0)


if __name__ == "__main__":
    main()
