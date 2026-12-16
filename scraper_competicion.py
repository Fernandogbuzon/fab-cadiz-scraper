#!/usr/bin/env python3
"""
Scraper Competiciones – Federación Andaluza de Baloncesto (Cádiz)
================================================================
Extrae calendario completo + clasificaciones de TODAS las competiciones,
categorías, fases y grupos.

Usa Playwright y los formularios ASP.NET públicos. Una denegación de la
federación detiene la pasada completa.

Carpetas de salida:
  src/data/<Competición>/<Categoría>/<Grupo>/<Fase>/
    ├── equipo-1.json
    ├── equipo-2.json
    └── clasificacion.json

Uso:
  python scraper_competicion.py                                   # Todas las competiciones
  python scraper_competicion.py --competicion "copa andalucia a"   # Filtrar competición
  python scraper_competicion.py --categoria "Senior Fem"           # Filtrar categoría
  python scraper_competicion.py --watch                            # Modo cron
  python scraper_competicion.py --headless                         # Intentar headless
"""

import asyncio
import json
import re
import sys
import os
import argparse
import logging
import unicodedata
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urljoin, urlsplit

from dotenv import load_dotenv
from pausa_fab import leer_pausa, registrar_restriccion
from fab_navegacion import FuenteRestringida, abrir_pagina, crear_browser, pausa, seleccionar_dropdown
from scraper_precheck import CentralRestringida
from scraper_common import (
    build_stable_match_key,
    competition_storage_slug,
    con_marcador_validado,
    es_equipo_del_club,
    extraer_partidos_pagina,
    marcador_confirmado,
    seasonal_match_key,
    fecha_iso,
    slugify as _shared_slugify,
)

# Cargar .env desde la carpeta del script
load_dotenv(Path(__file__).parent / ".env")

# ─── Supabase ────────────────────────────────────────────────────────────────

_supabase_client = None

def get_supabase():
    """Inicializa Supabase client (lazy). Usa el proyecto CENTRAL de competiciones."""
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
        logger.warning("⚠️ Faltan las credenciales de Supabase Central.")
        return None
    try:
        from supabase import create_client
        _supabase_client = create_client(url, key)
        logger.info("✅ Supabase conectado")
        return _supabase_client
    except Exception as e:
        logger.error(f"❌ Error conectando Supabase: {e}")
        return None

# ─── Configuración (desde team_config.json) ─────────────────────────────────

SCRIPT_DIR = Path(__file__).parent
CONFIG_FILE = SCRIPT_DIR / "team_config.json"

def cargar_config() -> dict:
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(
            f"No se encontró {CONFIG_FILE}. "
            "Copia team_config.example.json → team_config.json y ajústalo a tu equipo."
        )
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))

_CFG = cargar_config()
TEAM_NAME = _CFG["team_name"]
TEAM_SLUG = _CFG["team_slug"]
SEASON = _CFG["season"]
COMPETICIONES = _CFG["competitions"]
PROVINCE_BASE_URL = _CFG.get("province_base_url", "").rstrip("/")
PLAYOFF_FORMATS = _CFG.get("playoff_formats", [])
# Si True, obtiene las URLs de competiciones desde club_competitions de Supabase
# en lugar de leerlas de team_config.json.
COMPETITIONS_FROM_DB = _CFG.get("competitions_from_db", False)


def get_series_format(comp_slug: str, cat_slug: str, fase_slug: str) -> dict:
    """
    Retorna el formato de serie (series_games, tiebreak) para una combinación
    competicion/categoría/fase, según lo definido en team_config.json.
    Fallback: {series_games: 3, tiebreak: None} (mejor de 3, sin desempate).
    """
    is_senior = "senior" in cat_slug.lower()
    for fmt in PLAYOFF_FORMATS:
        # Comprobar que aplica a esta competición (lista vacía = default, no match here)
        comp_list = fmt.get("competitions", [])
        if comp_list and comp_slug not in comp_list:
            continue
        # Comprobar que aplica a esta categoría
        cats = fmt.get("categories", "all")
        if cats == "non-senior" and is_senior:
            continue
        if cats == "senior" and not is_senior:
            continue
        if isinstance(cats, list) and cat_slug not in cats:
            continue
        # Buscar la fase específica o el default del formato
        phases = fmt.get("phases", {})
        phase_cfg = phases.get(fase_slug) or phases.get("_default")
        if phase_cfg:
            return phase_cfg
    # Fallback: mejor de 3
    return {"series_games": 3, "tiebreak": None}

# ASP.NET dropdown names (para __doPostBack)
DDL_CATEGORIAS = "ctl00$ctl00$contenedor_informacion$contenedor_informacion_con_lateral$DDLCategorias"
DDL_FASES = "ctl00$ctl00$contenedor_informacion$contenedor_informacion_con_lateral$DDLFases"
DDL_GRUPOS = "ctl00$ctl00$contenedor_informacion$contenedor_informacion_con_lateral$DDLGrupos"

# CSS selectors
SEL_CAT = f"select[name='{DDL_CATEGORIAS}']"
SEL_FASE = f"select[name='{DDL_FASES}']"
SEL_GRUPO = f"select[name='{DDL_GRUPOS}']"

# ─── Logging ─────────────────────────────────────────────────────────────────

LOG_DIR = SCRIPT_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "scraper_competicion.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)


# ─── Utilidades ──────────────────────────────────────────────────────────────

def slugify(text: str) -> str:
    return _shared_slugify(text)


def normalizar_carpeta(nombre: str) -> str:
    nombre = re.sub(r"\s+", " ", nombre).strip()
    nombre = re.sub(r"\s", "-", nombre)
    # Eliminar puntos finales (invalido en Windows y problematico para git)
    nombre = nombre.rstrip(".")
    return nombre


def generar_id(fecha: str, local: str, visitante: str, categoria: str) -> str:
    return slugify(f"{fecha}_{local}_{visitante}_{categoria}")


def _fecha_sort(f: str) -> str:
    try:
        p = f.split("/")
        return f"{p[2]}{p[1]}{p[0]}" if len(p) == 3 else "00000000"
    except Exception:
        return "00000000"


async def esperar_dropdown_con_opciones(page, selector: str, timeout: int = 15000) -> bool:
    """Espera a que un dropdown tenga al menos una opción con valor cargada.
    Más preciso que una pausa fija: retorna en cuanto el DOM está listo."""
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


# ─── Browser helpers ─────────────────────────────────────────────────────────

async def esperar_pagina(page, timeout: int = 60000) -> bool:
    try:
        await page.wait_for_selector(SEL_CAT, timeout=timeout, state="visible")
        return True
    except Exception:
        return False


async def obtener_opciones(page, selector: str) -> list[dict]:
    """Lee las opciones de un <select> en la página."""
    return await page.eval_on_selector_all(
        selector + " option",
        "opts => opts.map(o => ({value: o.value, text: o.textContent.trim().replace(/\\s+/g, ' ')}))",
    )


async def opciones_calendario(page, selector, solo_visibles):
    opciones = [o for o in await obtener_opciones(page, selector) if o["value"]]
    if solo_visibles:
        valor = await page.locator(selector).input_value()
        opciones = [o for o in opciones if o["value"] == valor]
        if len(opciones) != 1:
            raise CalendarioIncompleto("La página no identifica un filtro activo inequívoco.")
    return opciones


# ─── Extracción de partidos ──────────────────────────────────────────────────

class CalendarioIncompleto(RuntimeError):
    """La lectura del grupo no permite reemplazar la copia confirmada."""


async def extraer_partidos(page, categoria: str, fase: str, grupo: str, competicion_nombre: str = "") -> list[dict]:
    try:
        partidos = await extraer_partidos_pagina(page)
    except FuenteRestringida:
        raise
    except Exception as error:
        raise CalendarioIncompleto(f"Calendario ilegible para {categoria} / {grupo}: {error}") from error
    for partido in partidos:
        partido.update(
            categoria_completa=f"{categoria} - {fase} - {grupo}", fase=fase, grupo=grupo, competicion=competicion_nombre
        )
    return partidos


# ─── Agrupación y clasificación ──────────────────────────────────────────────

def agrupar_por_equipo(partidos: list[dict]) -> dict[str, list[dict]]:
    equipos: dict[str, list[dict]] = {}
    for p in partidos:
        loc, vis = p["local"], p["visitante"]
        if "DESCANSA" in loc or "DESCANSA" in vis:
            continue
        base = {
            "competicion": p["competicion"],
            "marcador_local": p["marcador_local"],
            "marcador_visitante": p["marcador_visitante"],
            "fecha": p["fecha"], "hora": p["hora"],
            "pabellon": p["pabellon"],
            "es_resultado": p["es_resultado"],
            "estado": "finalizado" if p["es_resultado"] else "proximo",
            "jornada": p["jornada"],
        }
        equipos.setdefault(loc, []).append({
            **base, "categoria": p["categoria_completa"],
            "equipo": loc, "rival": vis, "ubicacion": "Local",
            "id": generar_id(p["fecha"], loc, vis, p["categoria_completa"]),
        })
        equipos.setdefault(vis, []).append({
            **base, "categoria": p["categoria_completa"],
            "equipo": vis, "rival": loc, "ubicacion": "Visitante",
            "id": generar_id(p["fecha"], loc, vis, p["categoria_completa"]),
        })
    return equipos


def calcular_clasificacion(partidos: list[dict], cat: str, fase: str, grupo: str, competicion_nombre: str = "") -> dict:
    partidos = [p for p in partidos if marcador_confirmado(p)]
    stats: dict[str, dict] = {}
    for p in partidos:
        loc, vis = p["local"], p["visitante"]
        if "DESCANSA" in loc or "DESCANSA" in vis:
            continue
        ml, mv = p["marcador_local"], p["marcador_visitante"]

        for eq in (loc, vis):
            if eq not in stats:
                stats[eq] = {"equipo": eq, "partidos_jugados": 0, "partidos_ganados": 0,
                             "partidos_perdidos": 0, "puntos_favor": 0, "puntos_contra": 0,
                             "diferencia": 0, "puntos": 0}

        stats[loc]["partidos_jugados"] += 1
        stats[loc]["puntos_favor"] += ml
        stats[loc]["puntos_contra"] += mv
        stats[vis]["partidos_jugados"] += 1
        stats[vis]["puntos_favor"] += mv
        stats[vis]["puntos_contra"] += ml

        if ml > mv:
            stats[loc]["partidos_ganados"] += 1
            stats[loc]["puntos"] += 2
            stats[vis]["partidos_perdidos"] += 1
            stats[vis]["puntos"] += 1
        elif mv > ml:
            stats[vis]["partidos_ganados"] += 1
            stats[vis]["puntos"] += 2
            stats[loc]["partidos_perdidos"] += 1
            stats[loc]["puntos"] += 1

    clasificacion = list(stats.values())
    for eq in clasificacion:
        eq["diferencia"] = eq["puntos_favor"] - eq["puntos_contra"]

    # ── Desempate por enfrentamientos directos ────────────────────────────────
    # Paso 1: ordenar por puntos para identificar grupos empatados
    clasificacion.sort(key=lambda x: (-x["puntos"], -x["diferencia"], -x["puntos_favor"]))

    # Paso 2: para cada grupo con los mismos puntos, calcular mini-tabla h2h
    i = 0
    resultado_final: list[dict] = []
    while i < len(clasificacion):
        j = i + 1
        while j < len(clasificacion) and clasificacion[j]["puntos"] == clasificacion[i]["puntos"]:
            j += 1
        grupo = clasificacion[i:j]
        if len(grupo) > 1:
            nombres_grupo = {eq["equipo"] for eq in grupo}
            # Acumular stats sólo entre equipos del grupo
            h2h: dict[str, dict] = {eq["equipo"]: {"wins": 0, "pf": 0, "pc": 0} for eq in grupo}
            for p in partidos:
                loc, vis = p["local"], p["visitante"]
                if loc not in nombres_grupo or vis not in nombres_grupo:
                    continue
                ml, mv = p["marcador_local"], p["marcador_visitante"]
                h2h[loc]["pf"] += ml; h2h[loc]["pc"] += mv
                h2h[vis]["pf"] += mv; h2h[vis]["pc"] += ml
                if ml > mv:
                    h2h[loc]["wins"] += 1
                elif mv > ml:
                    h2h[vis]["wins"] += 1
            # Ordenar grupo: victorias h2h → diferencia h2h → diferencia global → puntos_favor
            grupo.sort(key=lambda x: (
                -h2h[x["equipo"]]["wins"],
                -(h2h[x["equipo"]]["pf"] - h2h[x["equipo"]]["pc"]),
                -x["diferencia"],
                -x["puntos_favor"],
            ))
        resultado_final.extend(grupo)
        i = j

    clasificacion = resultado_final
    for i, eq in enumerate(clasificacion, 1):
        eq["posicion"] = i

    return {
        "categoria": f"{cat} - {fase} - {grupo}",
        "competicion": competicion_nombre,
        "ultima_actualizacion": datetime.now().isoformat(),
        "clasificacion": clasificacion,
    }


# ─── URLs dinámicas desde club_competitions ──────────────────────────────────

def obtener_urls_desde_db() -> list[str]:
    """
    Lee las URLs de competición desde club_competitions de Supabase.
    Filtra por club activo (clubs.active=true) y enlace activo (club_competitions.active=true).
    Fallback a COMPETICIONES del config si falla.
    """
    sb = get_supabase()
    if not sb:
        return COMPETICIONES
    try:
        res = sb.table("club_competitions").select(
            "competition_url, clubs!inner(active)"
        ).eq("active", True).eq("clubs.active", True).execute()
        urls = list({r["competition_url"] for r in (res.data or []) if r.get("competition_url")})
        if urls:
            logger.info(f"📡 {len(urls)} URL(s) de competición obtenidas desde DB (club_competitions)")
            return urls
        logger.warning("⚠️ club_competitions vacío, usando config local")
    except Exception as e:
        logger.warning(f"⚠️ No se pudo leer club_competitions: {e}. Usando config.")
    return COMPETICIONES


# ─── Resolución de IDs de competición por temporada ──────────────────────────

_RE_COMP_URL = re.compile(r"/delegacion-competicion-(\d+)/([^/?#]+)")


def _comp_id_y_slug(url: str) -> tuple[str, str]:
    """Extrae (id, slug) de una URL de competición. ('', '') si no encaja."""
    m = _RE_COMP_URL.search(url or "")
    if not m:
        return "", ""
    return m.group(1), unquote(m.group(2)).lower()


async def resolver_urls_actuales(page, urls: list[str], *, provincial: bool = False) -> list[str]:
    """Sustituye IDs de competición caducados por los publicados hoy.

    La federación renumera `delegacion-competicion-<id>` cada temporada pero
    conserva el slug (`comp-copa-andalucia-a`, ...). Sin esto, el scraper deja
    de funcionar en silencio en cada cambio de temporada. Si el índice falla
    usamos las URLs configuradas, salvo que la FAB haya denegado el acceso.
    """
    if not PROVINCE_BASE_URL:
        if provincial:
            raise RuntimeError("Falta el índice de competiciones de la provincia.")
        return urls
    try:
        await abrir_pagina(page, PROVINCE_BASE_URL + "/")
        if provincial:
            comprobar_ruta_provincial(page.url, PROVINCE_BASE_URL + "/")
        await page.wait_for_selector("a[href*='delegacion-competicion-']", state="attached", timeout=15000)
        hrefs = await page.eval_on_selector_all(
            "a[href*='delegacion-competicion-']",
            "els => els.map(e => e.getAttribute('href'))",
        )
    except FuenteRestringida:
        raise
    except Exception as e:
        if provincial:
            raise RuntimeError("No se pudo verificar el índice provincial de la FAB.") from e
        logger.warning(f"⚠️ No se pudo leer el índice de competiciones: {e}. Uso URLs del config.")
        return urls

    vigentes: dict[str, str] = {}
    base = urlsplit(PROVINCE_BASE_URL)
    for href in hrefs or []:
        parsed = urlsplit(urljoin(PROVINCE_BASE_URL + "/", href or ""))
        if (parsed.scheme, parsed.netloc) != (base.scheme, base.netloc):
            continue
        if not re.fullmatch(re.escape(base.path) + r"/delegacion-competicion-\d+/[^/\\]+/?", unquote(parsed.path)):
            continue
        actual = parsed._replace(query="", fragment="").geturl().rstrip("/")
        _, slug = _comp_id_y_slug(actual)
        if provincial and slug in vigentes and _comp_id_y_slug(vigentes[slug])[0] != _comp_id_y_slug(actual)[0]:
            raise RuntimeError(f"El índice asigna varios identificadores a la competición {slug}.")
        vigentes[slug] = actual

    if not vigentes:
        if provincial:
            raise RuntimeError("El índice provincial no contiene competiciones verificables.")
        logger.warning("⚠️ Índice sin enlaces de competición. Uso URLs del config.")
        return urls

    if provincial:
        return list(vigentes.values())

    resueltas = []
    for url in urls:
        cid, slug = _comp_id_y_slug(url)
        actual = vigentes.get(slug)
        if actual and _comp_id_y_slug(actual)[0] != cid:
            logger.warning(
                f"🔄 '{slug}': ID {cid} caducado → {_comp_id_y_slug(actual)[0]}. "
                f"Actualiza team_config.json: {actual}"
            )
            resueltas.append(actual)
        else:
            resueltas.append(url)
    if _CFG.get("discover_club_competitions") and not COMPETITIONS_FROM_DB:
        conocidas = {_comp_id_y_slug(url)[1] for url in urls}
        resueltas.extend(url for slug, url in vigentes.items() if slug not in conocidas)
    return list(dict.fromkeys(resueltas))


# ─── Content hashing (detección de cambios) ──────────────────────────────────

def _hash_partidos(partidos: list[dict]) -> str:
    """Hash SHA-256 reproducible de los partidos de un grupo para detectar cambios."""
    key_fields = ["jornada", "fecha", "local", "visitante", "marcador_local", "marcador_visitante", "hora", "pabellon"]
    normalized = sorted(
        [{k: p.get(k) for k in key_fields} for p in map(con_marcador_validado, partidos)],
        key=lambda p: (p.get("fecha", ""), p.get("local", ""), p.get("visitante", ""))
    )
    # Version 2 invalidates hashes recorded before writes finished in older runs.
    payload = {"version": 2, "partidos": normalized}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _grupo_sin_cambios(sb, group_id: str, new_hash: str) -> bool:
    """Compare only with a successfully persisted group; never advance its hash."""
    try:
        res = sb.table("content_hashes").select("content_hash").eq(
            "entity_type", "group"
        ).eq("entity_id", group_id).limit(1).execute()
        return bool(res.data and res.data[0].get("content_hash") == new_hash)
    except Exception as e:
        logger.warning(f"      ⚠️ content_hashes read error: {e}")
        return False  # En caso de error, proceder con upsert normal


def _guardar_hash(sb, group_id: str, new_hash: str):
    """Stamp after every write succeeds; a stamp failure only repeats safe writes."""
    try:
        sb.rpc("check_content_changed", {
            "p_entity_type": "group",
            "p_entity_id": group_id,
            "p_new_hash": new_hash,
        }).execute()
    except Exception as e:
        logger.warning(f"      ⚠️ No se pudo guardar content_hashes: {e}")


# ─── scraper_runs: registro de ejecuciones ───────────────────────────────────

def _run_comenzar(run_type: str = "full") -> Optional[str]:
    """Registra el inicio de una ejecución. Devuelve el run_id."""
    sb = get_supabase()
    if not sb:
        return None
    try:
        res = sb.table("scraper_runs").insert({
            "run_type": run_type,
            "status": "running",
            "club_ids": [],
        }).execute()
        return res.data[0]["id"] if res.data else None
    except Exception as e:
        if "exceed_egress_quota" in str(e):
            raise CentralRestringida("Supabase CENTRAL: cuota de transferencia agotada.") from None
        logger.warning(f"  ⚠️ No se pudo registrar scraper_run: {e}")
        return None


def _run_finalizar(run_id: Optional[str], status: str, comps: int,
                   groups_scraped: int, groups_skipped: int,
                   matches_upserted: int, errors: list):
    """Actualiza el registro de ejecución al finalizar."""
    if not run_id:
        return
    sb = get_supabase()
    if not sb:
        return
    try:
        sb.table("scraper_runs").update({
            "status": status,
            "competitions_processed": comps,
            "groups_scraped": groups_scraped,
            "groups_skipped": groups_skipped,
            "matches_upserted": matches_upserted,
            "errors": errors,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }, returning="minimal").eq("id", run_id).execute()
    except Exception as e:
        logger.warning(f"  ⚠️ No se pudo actualizar scraper_run: {e}")


# ─── Guardado Supabase ───────────────────────────────────────────────────────

# Cache en memoria para IDs de entidades ya upsertadas en esta ejecución.
# Evita re-upserts reduntantes: con 3 competiciones x 5 cats x 4 grupos = 60 groups,
# sin caché habría 60 upserts de competition + 60 de category + 60 de group.
_entity_cache: dict = {}
_supports_normalized_match_fields: Optional[bool] = None


def _upsert_competition(sb, comp_nombre: str, comp_carpeta: str, comp_url: str) -> str | None:
    """Asegura que la competición existe. Devuelve su UUID."""
    slug = competition_storage_slug(comp_carpeta, SEASON)
    cache_key = f"comp:{slug}"
    if cache_key in _entity_cache:
        return _entity_cache[cache_key]
    try:
        res = sb.table("competitions").upsert(
            {"slug": slug, "season": SEASON, "name": comp_nombre, "url": comp_url, "updated_at": datetime.now(timezone.utc).isoformat()},
            on_conflict="slug"
        ).execute()
        result = res.data[0]["id"] if res.data else None
        if result:
            _entity_cache[cache_key] = result
        return result
    except Exception as e:
        logger.error(f"  ❌ Supabase upsert competition: {e}")
        return None


def _upsert_category(sb, comp_id: str, cat_nombre: str) -> str | None:
    slug = normalizar_carpeta(cat_nombre)
    cache_key = f"cat:{comp_id}:{slug}"
    if cache_key in _entity_cache:
        return _entity_cache[cache_key]
    try:
        res = sb.table("comp_categories").upsert(
            {"competition_id": comp_id, "slug": slug, "name": cat_nombre},
            on_conflict="competition_id,slug"
        ).execute()
        result = res.data[0]["id"] if res.data else None
        if result:
            _entity_cache[cache_key] = result
        return result
    except Exception as e:
        logger.error(f"  ❌ Supabase upsert category: {e}")
        return None


def _upsert_group(sb, cat_id: str, fase: str, grupo: str) -> str | None:
    phase = normalizar_carpeta(fase)
    name = normalizar_carpeta(grupo)
    cache_key = f"group:{cat_id}:{phase}:{name}"
    if cache_key in _entity_cache:
        return _entity_cache[cache_key]
    try:
        res = sb.table("comp_groups").upsert(
            {"category_id": cat_id, "phase": phase, "name": name},
            on_conflict="category_id,phase,name"
        ).execute()
        result = res.data[0]["id"] if res.data else None
        if result:
            _entity_cache[cache_key] = result
        return result
    except Exception as e:
        logger.error(f"  ❌ Supabase upsert group: {e}")
        return None

def _is_missing_normalized_column_error(exc: Exception) -> bool:
    text = str(exc).lower()
    normalized_cols = ("fecha_iso", "local_slug", "visitante_slug", "stable_match_key")
    return any(col in text for col in normalized_cols) and (
        "column" in text or "schema cache" in text or "could not find" in text
    )


def _strip_normalized_match_fields(rows: list[dict]) -> list[dict]:
    normalized_cols = {"fecha_iso", "local_slug", "visitante_slug", "stable_match_key"}
    return [{k: v for k, v in row.items() if k not in normalized_cols} for row in rows]


def _upsert_matches_batch(sb, rows: list[dict]) -> bool:
    """Upsert matches, falling back when optional normalized columns are absent."""
    global _supports_normalized_match_fields
    if not rows:
        return True

    use_normalized = _supports_normalized_match_fields is not False
    rows_to_write = rows if use_normalized else _strip_normalized_match_fields(rows)

    try:
        for i in range(0, len(rows_to_write), 100):
            sb.table("matches").upsert(rows_to_write[i:i+100], on_conflict="match_key", returning="minimal").execute()
        if use_normalized:
            _supports_normalized_match_fields = True
        return True
    except Exception as e:
        if use_normalized and _is_missing_normalized_column_error(e):
            logger.warning("      ⚠️ Columnas normalizadas no disponibles en DB; usando contrato legacy.")
            _supports_normalized_match_fields = False
            legacy_rows = _strip_normalized_match_fields(rows)
            for i in range(0, len(legacy_rows), 100):
                sb.table("matches").upsert(legacy_rows[i:i+100], on_conflict="match_key", returning="minimal").execute()
            return True
        raise


def guardar_supabase(
    partidos: list[dict], clasif: dict,
    cat: str, grupo: str, fase: str,
    comp_nombre: str, comp_carpeta: str, comp_url: str
) -> bool:
    """
    Guarda partidos y clasificaciones en Supabase.
    Retorna True si hubo cambios (datos escritos), False si el grupo no cambió (hash idéntico).
    """
    jugables = [p for p in partidos if "DESCANSA" not in p["local"].upper() and "DESCANSA" not in p["visitante"].upper()]
    marcador_parcial = any((p.get("marcador_local") is None) != (p.get("marcador_visitante") is None) for p in jugables)
    if not jugables or marcador_parcial:
        raise CalendarioIncompleto(f"Calendario incompleto para {cat} / {grupo}. Se conserva el grupo guardado.")
    sb = get_supabase()
    if not sb:
        raise RuntimeError("Supabase no disponible para guardar el calendario")

    # 1. Competición
    comp_id = _upsert_competition(sb, comp_nombre, comp_carpeta, comp_url)
    if not comp_id:
        raise RuntimeError(f"No se pudo guardar la competición {comp_nombre}")

    # 2. Categoría
    cat_id = _upsert_category(sb, comp_id, cat)
    if not cat_id:
        raise RuntimeError(f"No se pudo guardar la categoría {cat}")

    # 3. Grupo
    group_id = _upsert_group(sb, cat_id, fase, grupo)
    if not group_id:
        raise RuntimeError(f"No se pudo guardar el grupo {grupo}")

    # ── Verificar content hash (delta): si los datos no cambiaron, saltar escrituras ──
    nuevo_hash = _hash_partidos(partidos)
    if _grupo_sin_cambios(sb, group_id, nuevo_hash):
        logger.info(f"      ⏭️  Sin cambios (hash idéntico), saltando escrituras Supabase")
        return False

    # Las filas publicadas conservan su UUID, enlaces y reintentos. Una alta nueva
    # incluye el grupo incluso si coinciden fecha y nombres con otro grupo.
    previous = {}
    offset = 0
    while True:
        pagina = (sb.table("matches").select("match_key, estado, hora", count="exact")
                  .eq("group_id", group_id).order("match_key").range(offset, offset + 499).execute())
        filas = pagina.data or []
        previous.update({fila["match_key"]: fila for fila in filas})
        offset += len(filas)
        if not filas or (pagina.count is not None and offset >= pagina.count):
            break

    # 4. Partidos – upsert por match_key (dedup por match_key para evitar error 21000)
    matches_dict = {}
    for p in map(con_marcador_validado, jugables):
        loc = p.get("local", "").strip()
        vis = p.get("visitante", "").strip()

        # match_key: fecha + equipos ordenados + categoría (dedup)
        match_key = seasonal_match_key(SEASON, comp_carpeta, p.get("fecha", ""), loc, vis, cat)

        if match_key not in previous:
            match_key = f"{match_key}_{group_id}"

        estado = "finalizado" if p.get("es_resultado") else "proximo"
        # Si ya existe, preferir la versión con resultado
        if match_key in matches_dict and not p.get("es_resultado") and matches_dict[match_key].get("es_resultado"):
            continue
        matches_dict[match_key] = {
            "match_key": match_key,
            "group_id": group_id,
            "competition_id": comp_id,
            "jornada": p.get("jornada", ""),
            "fecha": p.get("fecha", ""),
            "fecha_iso": fecha_iso(p.get("fecha", "")) or None,
            "hora": p.get("hora", ""),
            "local": loc,
            "visitante": vis,
            "local_slug": slugify(loc),
            "visitante_slug": slugify(vis),
            "stable_match_key": build_stable_match_key(
                competition_storage_slug(comp_carpeta, SEASON),
                cat,
                fase,
                grupo,
                p.get("jornada", ""),
                loc,
                vis,
            ),
            "marcador_local": p.get("marcador_local"),
            "marcador_visitante": p.get("marcador_visitante"),
            "pabellon": p.get("pabellon", ""),
            "es_resultado": p.get("es_resultado", False),
            "estado": estado,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    for key, match in matches_dict.items():
        if previous.get(key, {}).get("estado") == "finalizado" and not match["es_resultado"]:
            raise CalendarioIncompleto(f"La FAB omitió un marcador publicado de {cat} / {grupo}. Se conserva el grupo guardado.")

    # ── Detectar series ya cerradas en fases playoff para eliminar ghost games ──
    # Se consulta el formato de serie en team_config.json (playoff_formats).
    # Para formatos "best of 2": la serie está cerrada cuando se han jugado los 2 partidos
    # (tanto si queda 2-0 como si queda 1-1 con desempate por puntos).
    # Para "best of 3" (por defecto): la serie cierra cuando un equipo acumula 2 victorias.
    fase_upper = fase.upper().replace("-", " ")
    is_playoff_phase = any(kw in fase_upper for kw in ("CUARTOS", "SEMIFINAL", "FASE FINAL", "PLAY OFF", "PLAYOFF"))
    if is_playoff_phase:
        # Obtener formato desde configuración
        comp_slug_fmt = slugify(comp_carpeta)
        cat_slug_fmt  = slugify(cat)
        fase_slug_fmt = slugify(fase)
        fmt = get_series_format(comp_slug_fmt, cat_slug_fmt, fase_slug_fmt)
        series_games = fmt.get("series_games", 3)

        # Contar victorias Y partidos jugados por emparejamiento
        series_wins: dict[str, dict[str, int]] = {}   # pair_key → {team: wins}
        series_played: dict[str, int] = {}             # pair_key → games played (with result)
        for mk, m in matches_dict.items():
            if not m.get("es_resultado"):
                continue
            ml = m.get("marcador_local")
            mv = m.get("marcador_visitante")
            if ml is None or mv is None:
                continue
            pair_key = "_".join(sorted([m["local"], m["visitante"]]))
            series_played[pair_key] = series_played.get(pair_key, 0) + 1
            if not series_wins.get(pair_key):
                series_wins[pair_key] = {}
            winner = m["local"] if ml > mv else m["visitante"] if mv > ml else None
            if winner:
                series_wins[pair_key][winner] = series_wins[pair_key].get(winner, 0) + 1

        # Eliminar ghost games (partidos sin resultado):
        # - Serie cerrada por mayoría de victorias (any wins >= ceil(series_games/2)+1)
        # - O todos los partidos del formato ya se han jugado (played >= series_games)
        majority_wins = (series_games // 2) + 1
        ghost_keys = []
        for mk, m in matches_dict.items():
            if m.get("es_resultado"):
                continue
            pair_key = "_".join(sorted([m["local"], m["visitante"]]))
            wins = series_wins.get(pair_key, {})
            played = series_played.get(pair_key, 0)
            clinched_by_wins   = any(w >= majority_wins for w in wins.values())
            all_games_played   = played >= series_games
            if clinched_by_wins or all_games_played:
                ghost_keys.append(mk)
        for gk in ghost_keys:
            del matches_dict[gk]
            logger.info(f"      🚫 Ghost game eliminado (serie cerrada): {gk}")

    matches_to_upsert = list(matches_dict.values())
    current_keys = set(matches_dict.keys())

    if matches_to_upsert:
        # Un horario nuevo necesita un presupuesto nuevo de consultas, incluso
        # si se ha adelantado. La cancelación explícita siempre se conserva.
        TERMINAL_ESTADOS = {"esperando_resultado", "aplazado", "cancelado"}
        horarios_cambiados = set()
        for match in matches_to_upsert:
            old = previous.get(match["match_key"])
            if not old or match["es_resultado"]:
                continue
            changed = (old.get("hora") or "").strip() != (match.get("hora") or "").strip()
            if changed:
                horarios_cambiados.add(match["match_key"])
            if old.get("estado") in TERMINAL_ESTADOS and (not changed or old["estado"] == "cancelado"):
                match["estado"] = old["estado"]

        # Limpiar antes del upsert: si este falla, repetirlo sigue siendo seguro
        # y no perdemos la evidencia del horario anterior para reiniciar consultas.
        changed_keys = sorted(horarios_cambiados)
        for i in range(0, len(changed_keys), 50):
            sb.table("scraper_retries").delete(returning="minimal").in_("match_key", changed_keys[i:i + 50]).execute()
        try:
            _upsert_matches_batch(sb, matches_to_upsert)
            logger.info(f"      🗄️  Supabase: {len(matches_to_upsert)} partidos")
        except Exception as e:
            logger.error(f"      ❌ Supabase upsert matches: {e}")
            raise

    # ── Limpiar partidos obsoletos de este grupo ──────────────────────────────
    # Elimina: matches con fecha cambiada por la federación (Issue 3),
    # ghost games ya conocidos (Issue 4), y matches con group_id incorrecto (Issue 1).
    # Solo actúa sobre partidos de ESTE group_id — no toca otros grupos.
    try:
        stale_keys = previous.keys() - current_keys
        if stale_keys:
            stale_list = list(stale_keys)
            for i in range(0, len(stale_list), 50):
                batch = stale_list[i:i+50]
                sb.table("matches").delete(returning="minimal").eq("group_id", group_id).in_("match_key", batch).execute()
            logger.info(f"      🗄️  Supabase: eliminados {len(stale_keys)} partidos obsoletos {list(stale_keys)[:3]}")
    except Exception as e:
        logger.error(f"      ❌ Supabase cleanup matches: {e}")
        raise

    # 5. Clasificaciones – reemplazar por group_id
    clasif_data = clasif.get("clasificacion", [])
    if clasif_data:
        try:
            standings_rows = []
            for eq in clasif_data:
                standings_rows.append({
                    "group_id": group_id,
                    "equipo": eq.get("equipo", ""),
                    "posicion": eq.get("posicion", 0),
                    "partidos_jugados": eq.get("partidos_jugados", 0),
                    "partidos_ganados": eq.get("partidos_ganados", 0),
                    "partidos_perdidos": eq.get("partidos_perdidos", 0),
                    "puntos_favor": eq.get("puntos_favor", 0),
                    "puntos_contra": eq.get("puntos_contra", 0),
                    "diferencia": eq.get("diferencia", 0),
                    "puntos": eq.get("puntos", 0),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                })
            # Upsert in-place sobre UNIQUE(group_id, equipo): elimina la ventana vacía del
            # patrón delete+insert (un fallo entre ambos dejaba el grupo SIN clasificación,
            # visible para adesa80-web). Luego borra equipos que ya no están en la tabla.
            sb.table("standings").upsert(standings_rows, on_conflict="group_id,equipo", returning="minimal").execute()
            equipos_actuales = [r["equipo"] for r in standings_rows]
            if equipos_actuales:
                sb.table("standings").delete(returning="minimal").eq("group_id", group_id).not_.in_(
                    "equipo", equipos_actuales
                ).execute()
            logger.info(f"      🗄️  Supabase: {len(standings_rows)} clasificaciones (upsert)")
        except Exception as e:
            logger.error(f"      ❌ Supabase standings: {e}")
            raise

    _guardar_hash(sb, group_id, nuevo_hash)
    return True


# ─── Nombre de competición desde la página ──────────────────────────────────

def nombre_competicion_desde_url(url: str) -> str:
    """Extrae un nombre legible del slug de la URL como fallback."""
    from urllib.parse import unquote
    slug = unquote(url.rstrip("/").split("/")[-1])
    return slug.replace("-", " ").title()


async def obtener_nombre_competicion(page) -> str:
    """Lee el título de la competición del <h1> de la página."""
    try:
        h1 = await page.eval_on_selector(
            "h1, .titulo_seccion h2, .titulo_seccion h1",
            "el => el.textContent.trim().replace(/\\s+/g, ' ')"
        )
        if h1:
            return h1
    except Exception:
        pass
    return ""


def carpeta_competicion(nombre: str) -> str:
    """Convierte nombre de competición a nombre de carpeta."""
    nombre = re.sub(r"\s+", " ", nombre).strip()
    # Capitalizar palabras, reemplazar espacios por guiones
    nombre = re.sub(r"\s", "-", nombre)
    # Eliminar puntos finales (invalido en Windows y problematico para git)
    nombre = nombre.rstrip(".")
    return nombre


# ─── Scraper de una competición ──────────────────────────────────────────────

def nombres_club_del_grupo(partidos: list[dict], solo_temporada: bool) -> set[str]:
    inicio, fin = SEASON.split("-")
    nombres = set()
    for partido in partidos:
        if solo_temporada:
            fecha = fecha_iso(partido.get("fecha", ""))
            if not f"{inicio}-07-01" <= fecha < f"{fin}-07-01":
                continue
        for lado in ("local", "visitante"):
            nombre = partido[lado].strip()
            if es_equipo_del_club(nombre, TEAM_NAME):
                nombres.add(nombre)
    return nombres


def registrar_aliases_club(nombres: set[str], registrados: set[str]):
    nuevos = sorted(nombres - registrados)
    if not nuevos:
        return
    sb = get_supabase()
    if not sb:
        raise RuntimeError("Supabase no disponible para registrar los equipos del club")
    club = sb.table("clubs").select("id").eq("slug", TEAM_SLUG).eq("active", True).single().execute()
    filas = [{"club_id": club.data["id"], "team_name": nombre} for nombre in nuevos]
    sb.table("club_team_aliases").upsert(
        filas, on_conflict="club_id,team_name", ignore_duplicates=True, default_to_null=False, returning="minimal"
    ).execute()
    registrados.update(nuevos)


def guardar_grupo_central(partidos, nombres, registrados, cat, grupo, fase, comp, carpeta, url):
    registrar_aliases_club(nombres, registrados)
    logger.info(f"      👥 {len(agrupar_por_equipo(partidos))} equipos")
    clasificacion = calcular_clasificacion(partidos, cat, fase, grupo, comp)
    return guardar_supabase(partidos, clasificacion, cat, grupo, fase, comp, carpeta, url)


def indicar_salida(nombre):
    if salida := os.environ.get("GITHUB_OUTPUT"):
        with open(salida, "a", encoding="utf-8") as archivo:
            archivo.write(f"{nombre}=true\n")


class EspejoCentral:
    """Cuenta sólo el trabajo de CENTRAL durante una lectura provincial compartida."""
    def __init__(self):
        self.errores = []
        self.competiciones = 0
        self.partidos = 0
        self.escritos = 0
        self.sin_cambios = 0
        self.intentado = False
        self.restringido = False
        self.competiciones_fallidas = set()

    def comenzar(self):
        try:
            return _run_comenzar(run_type="full")
        except CentralRestringida as error:
            self.restringido = True
            self.errores.append({"destino": "central", "error": str(error)})
            logger.warning(error)
            return None

    def guardar(self, partidos, solo_club, registrados, cat, grupo, fase, comp, carpeta, url):
        if self.restringido or url in self.competiciones_fallidas:
            return
        nombres = nombres_club_del_grupo(partidos, solo_temporada=solo_club)
        if solo_club and not nombres:
            return
        if not self.intentado:
            indicar_salida("central_intentada")
            self.intentado = True
        try:
            cambio = guardar_grupo_central(partidos, nombres, registrados, cat, grupo, fase, comp, carpeta, url)
        except Exception as error:
            # Un fallo de CENTRAL no invalida los restantes grupos de la captura provincial.
            self.errores.append({"destino": "central", "url": url, "grupo": grupo, "error": str(error)})
            logger.error(f"      CENTRAL: {error}")
            if isinstance(error, CentralRestringida) or "exceed_egress_quota" in str(error):
                self.restringido = True
            elif not isinstance(error, CalendarioIncompleto):
                self.competiciones_fallidas.add(url)
            return
        self.partidos += len(partidos)
        if cambio:
            self.escritos += 1
        else:
            self.sin_cambios += 1


def comprobar_ruta_provincial(actual: str, esperada: str):
    a, e = urlsplit(actual), urlsplit(esperada)
    if (a.scheme, a.netloc, unquote(a.path).rstrip("/")) != (e.scheme, e.netloc, unquote(e.path).rstrip("/")):
        raise RuntimeError("La FAB no devolvió la página de la competición solicitada.")


def partidos_de_temporada(partidos: list[dict], temporada: str) -> tuple[list[dict], list[str]]:
    from scripts.temporada_provincial import fechas_de_partido

    inicio, fin = temporada.split("-")
    vigentes, sin_fecha, incidencias = [], [], []
    hay_otra_temporada = False
    for partido in partidos:
        if any("DESCANSA" in partido[lado].upper() for lado in ("local", "visitante")):
            continue
        fechas = [fecha_iso(f) for f in fechas_de_partido(partido)]
        validas = [f"{inicio}-07-01" <= f < f"{fin}-07-01" for f in fechas]
        if ("" in fechas or (any(validas) and not all(validas))
                or (marcador_confirmado(partido) and not fecha_iso(partido.get("fecha") or ""))):
            incidencias.append(f"Fecha no verificable: {partido['local']} – {partido['visitante']}.")
        elif not fechas:
            sin_fecha.append(partido)
        elif all(validas):
            vigentes.append(partido)
        else:
            hay_otra_temporada = True
    if hay_otra_temporada and vigentes:
        incidencias.append("El calendario mezcla temporadas. Sólo se conservan los partidos fechados de la temporada solicitada.")
    if sin_fecha:
        if vigentes and not hay_otra_temporada and not incidencias:
            # Un cruce pendiente hereda el contexto del grupo, nunca una fecha o un tanteo.
            vigentes.extend(sin_fecha)
        elif not hay_otra_temporada or vigentes or incidencias:
            incidencias.append(f"{len(sin_fecha)} partidos pendientes sin temporada verificable.")
    return vigentes, incidencias


async def scrape_una_competicion(
    page, url: str, filtro_cat: Optional[str] = None, solo_grupos_club: bool = False,
    errores_grupo: Optional[list] = None, *, almacen=None, espejo=None, grupos_verificados=None,
    solo_visibles=False,
) -> tuple[int, str, int, int]:
    """Scrapea una competición completa.
    Devuelve (total_partidos, comp_carpeta, grupos_escritos, grupos_saltados)."""

    logger.info(f"📡 Navegando a {url}")
    await abrir_pagina(page, url)
    if almacen is not None:
        comprobar_ruta_provincial(page.url, url)
    # La federación redirige a /errores?codigo=404 cuando el ID de competición
    # ya no existe (renumeración de temporada). Cortamos aquí en vez de esperar
    # 60 s a un selector que nunca va a aparecer.
    if "/errores" in (page.url or ""):
        raise RuntimeError(
            f"URL caducada: {url} redirige a {page.url}. "
            "Revisa los IDs de competición en team_config.json."
        )
    if not await esperar_pagina(page, timeout=60000):
        raise RuntimeError(f"No se pudo cargar la página de competición: {url}")
    # Esperar a que las categorías tengan opciones (más preciso que pausa fija)
    await esperar_dropdown_con_opciones(page, SEL_CAT)
    await pausa(1.2)

    # Obtener nombre real de la competición
    comp_nombre = await obtener_nombre_competicion(page)
    if not comp_nombre:
        comp_nombre = nombre_competicion_desde_url(url)
    comp_carpeta = carpeta_competicion(comp_nombre)

    logger.info(f"🏆 COMPETICIÓN: {comp_nombre}")
    logger.info(f"📂 Carpeta: {comp_carpeta}")

    # Leer categorías
    categorias = await opciones_calendario(page, SEL_CAT, solo_visibles)
    logger.info(f"📋 Categorías: {len(categorias)}")
    for c in categorias:
        logger.info(f"   - {c['text']}")

    if not categorias:
        if solo_grupos_club and almacen is None:
            logger.info("Competición descubierta pendiente de categorías publicadas.")
            return 0, comp_carpeta, 0, 0
        raise CalendarioIncompleto(f"La competición no tiene categorías disponibles: {url}")

    total_partidos = 0
    grupos_scrapeados = 0
    grupos_saltados = 0
    grupos_incompletos = 0
    grupos_fuera_temporada = 0
    aliases_registrados: set[str] = set()

    for cat_idx, cat in enumerate(categorias):
        cat_nombre = cat["text"]
        cat_value = cat["value"]

        if filtro_cat and filtro_cat.lower() not in cat_nombre.lower():
            continue

        logger.info(f"\n{'─' * 55}")
        logger.info(f"📂 CATEGORÍA: {cat_nombre}")

        ok = solo_visibles or await seleccionar_dropdown(page, SEL_CAT, DDL_CATEGORIAS, cat_value)
        if not ok:
            raise RuntimeError(f"No se pudo seleccionar la categoría {cat_nombre}")
        # Esperar a que las fases se carguen antes de leerlas
        await esperar_dropdown_con_opciones(page, SEL_FASE)

        # Leer fases
        fases = await opciones_calendario(page, SEL_FASE, solo_visibles)
        logger.info(f"  📑 Fases: {[f['text'] for f in fases]}")

        if not fases:
            logger.warning(f"  ⚠️ Sin fases")
            if almacen is not None:
                error = f"Sin fases verificables en {cat_nombre}."
                if errores_grupo is None:
                    raise CalendarioIncompleto(error)
                errores_grupo.append({"url": url, "error": error})
            continue

        for fase_idx, fase in enumerate(fases):
            fase_nombre = fase["text"]
            fase_value = fase["value"]
            logger.info(f"  📄 Fase: {fase_nombre}")

            ok = solo_visibles or await seleccionar_dropdown(page, SEL_FASE, DDL_FASES, fase_value)
            if not ok:
                raise RuntimeError(f"No se pudo seleccionar la fase {fase_nombre}")
            # Esperar a que los grupos se carguen antes de leerlos
            await esperar_dropdown_con_opciones(page, SEL_GRUPO)

            # Leer grupos
            grupos = await opciones_calendario(page, SEL_GRUPO, solo_visibles)
            logger.info(f"    📁 Grupos: {[g['text'] for g in grupos]}")

            if not grupos:
                logger.warning(f"    ⚠️ Sin grupos")
                if almacen is not None:
                    error = f"Sin grupos verificables en {cat_nombre} / {fase_nombre}."
                    if errores_grupo is None:
                        raise CalendarioIncompleto(error)
                    errores_grupo.append({"url": url, "error": error})
                continue

            for grupo_idx, grupo in enumerate(grupos):
                grupo_nombre = grupo["text"]
                grupo_value = grupo["value"]
                logger.info(f"    🏷️  Grupo: {grupo_nombre}")

                if almacen is not None:
                    await pausa(0.7)
                ok = solo_visibles or await seleccionar_dropdown(page, SEL_GRUPO, DDL_GRUPOS, grupo_value)
                if not ok:
                    raise RuntimeError(f"No se pudo seleccionar el grupo {grupo_nombre}")

                # Asegurar tab CALENDARIO activo
                try:
                    cal_tab = page.locator("#calendario-tab")
                    if not solo_visibles and await cal_tab.count() > 0:
                        aria = await cal_tab.get_attribute("aria-selected")
                        if aria != "true":
                            await cal_tab.click()
                            await pausa(1.0)
                except FuenteRestringida:
                    raise
                except Exception:
                    pass

                try:
                    if almacen is not None:
                        comprobar_ruta_provincial(page.url, url)
                    partidos = await extraer_partidos(page, cat_nombre, fase_nombre, grupo_nombre, comp_nombre)
                    if solo_visibles:
                        for selector, valor in ((SEL_CAT, cat_value), (SEL_FASE, fase_value), (SEL_GRUPO, grupo_value)):
                            if await page.locator(selector).input_value() != valor:
                                raise CalendarioIncompleto("El calendario cambió de grupo durante la lectura.")
                    if not partidos:
                        if almacen is not None:
                            raise CalendarioIncompleto(f"No hay partidos verificables en {cat_nombre} / {fase_nombre} / {grupo_nombre}.")
                        logger.info("      Sin partidos publicados")
                        continue
                    if almacen is not None:
                        partidos_completos = partidos
                        partidos, incidencias = partidos_de_temporada(partidos, SEASON)
                        if solo_visibles and incidencias:
                            raise CalendarioIncompleto(" / ".join(incidencias))
                        if partidos:
                            try:
                                hubo_cambios = almacen.guardar_grupo(
                                    partidos, cat_nombre, grupo_nombre, fase_nombre, comp_nombre, url,
                                    exigir_completo=solo_visibles,
                                )
                            except ValueError as error:
                                raise CalendarioIncompleto(str(error)) from error
                            incidencias.extend(almacen.incidencias)
                        if incidencias:
                            error = " / ".join(incidencias)
                            if errores_grupo is None or not partidos:
                                raise CalendarioIncompleto(error)
                            grupos_incompletos += 1
                            errores_grupo.append({"url": url, "grupo": grupo_nombre, "error": error})
                            logger.warning(error)
                        if not partidos:
                            grupos_fuera_temporada += 1
                            logger.info("      Grupo de otra temporada.")
                            continue
                        if grupos_verificados is not None and not incidencias:
                            grupos_verificados.add((url, cat_nombre, fase_nombre, grupo_nombre))
                        # CENTRAL reconcilia el grupo entero, incluidas bajas y clasificaciones.
                        # Una selección parcial de jornadas nunca se entrega a ese escritor.
                        if espejo is not None and not incidencias:
                            espejo.guardar(partidos_completos, solo_grupos_club, aliases_registrados,
                                           cat_nombre, grupo_nombre, fase_nombre, comp_nombre, comp_carpeta, url)
                    else:
                        nombres_club = nombres_club_del_grupo(partidos, solo_temporada=solo_grupos_club)
                        if solo_grupos_club and not nombres_club:
                            continue
                        hubo_cambios = guardar_grupo_central(
                            partidos, nombres_club, aliases_registrados, cat_nombre, grupo_nombre, fase_nombre,
                            comp_nombre, comp_carpeta, url
                        )
                except CalendarioIncompleto as error:
                    if errores_grupo is None:
                        raise
                    grupos_incompletos += 1
                    errores_grupo.append({"url": url, "grupo": grupo_nombre, "error": str(error)})
                    logger.error(f"      {error}")
                    continue
                total_partidos += len(partidos)
                logger.info(f"      📊 {len(partidos)} partidos")
                if hubo_cambios:
                    grupos_scrapeados += 1
                else:
                    grupos_saltados += 1

                if almacen is None:
                    await pausa(0.7)
            await pausa(0.9)
        await pausa(1.8)

    if (almacen is not None or not solo_grupos_club) and not filtro_cat and not total_partidos and not grupos_incompletos and not grupos_fuera_temporada:
        raise RuntimeError(f"La FAB no devolvió partidos para la competición configurada {comp_nombre}.")
    logger.info(f"\n  {comp_nombre}: {total_partidos} partidos "
                f"({grupos_scrapeados} grupos escritos, {grupos_saltados} sin cambios, {grupos_incompletos} incompletos)")
    return total_partidos, comp_carpeta, grupos_scrapeados, grupos_saltados


# ─── Scraper principal (todas las competiciones) ─────────────────────────────

async def scrape_todas(
    filtro_comp: Optional[str] = None,
    filtro_cat: Optional[str] = None,
    headless: bool = False,
    parallel: bool = False,
    *, almacen=None, espejo_central=False,
):
    # Obtener URLs: desde DB si está configurado, sino desde config local
    if espejo_central and almacen is None:
        raise ValueError("El espejo de CENTRAL requiere una captura provincial.")
    espejo = EspejoCentral() if espejo_central else None
    usa_central = almacen is None or espejo_central
    urls_base = obtener_urls_desde_db() if usa_central and COMPETITIONS_FROM_DB else COMPETICIONES

    logger.info("=" * 60)
    if almacen is None:
        logger.info(f"🏀 SCRAPER COMPETICIONES – {TEAM_NAME}")
        logger.info(f"📋 {len(urls_base)} competiciones {'(desde DB)' if COMPETITIONS_FROM_DB else '(desde config)'}")
    else:
        logger.info(f"Temporada provincial {SEASON} – todos los clubes del índice federativo.")
    logger.info("=" * 60)

    run_id = espejo.comenzar() if espejo_central else None
    if almacen is None:
        run_id = _run_comenzar(run_type="full")
    pw = browser = None

    gran_total_partidos = 0
    total_groups_scraped = 0
    total_groups_skipped = 0
    resultados = []
    run_errors: list = []
    run_status = "completed"
    grupos_verificados = set()
    recorrido_fiable = True
    provincial_completa = False
    solo_visibles = os.environ.get("FAB_SOLO_VISIBLES") == "1"
    fallo_navegador = asyncio.Event()

    def navegador_disponible():
        return not fallo_navegador.is_set() and not page.is_closed() and browser.is_connected()

    try:
        pw, browser, context, page = await crear_browser(headless=headless)
        if almacen is not None:
            page.on("crash", lambda _: fallo_navegador.set())
        slugs_configurados = {_comp_id_y_slug(url)[1] for url in urls_base}
        urls_base = await resolver_urls_actuales(page, urls_base, provincial=almacen is not None)
        if almacen is not None:
            ausentes = slugs_configurados - {_comp_id_y_slug(url)[1] for url in urls_base}
            if ausentes:
                recorrido_fiable = False
                mensaje = "Competiciones configuradas ausentes del índice: " + ", ".join(sorted(ausentes))
                logger.warning(mensaje)
                run_errors.append({"error": mensaje})
        urls_filtradas = []
        for url in urls_base:
            if solo_visibles and _comp_id_y_slug(url)[1] not in slugs_configurados:
                continue
            if filtro_comp:
                slug_decoded = unquote(url.rstrip("/").split("/")[-1]).lower()
                filtro_norm = filtro_comp.lower().replace(" ", "-")
                if filtro_norm not in slug_decoded:
                    continue
            urls_filtradas.append(url)

        # Una sola navegación en curso permite detener todo el origen en la primera denegación.
        if parallel:
            logger.info("Las competiciones se consultan en serie para respetar las restricciones de la FAB.")
        for comp_idx, url in enumerate(urls_filtradas):
            logger.info(f"\n{'═' * 60}")
            logger.info(f"🏆 [{comp_idx + 1}/{len(urls_filtradas)}] {url}")
            logger.info(f"{'═' * 60}")

            descubierta = _comp_id_y_slug(url)[1] not in slugs_configurados
            espejo_competicion = espejo
            if descubierta and (COMPETITIONS_FROM_DB or not _CFG.get("discover_club_competitions")):
                espejo_competicion = None
            try:
                incidencias_antes = len(run_errors)
                tp, comp_carpeta, gs, gsk = await scrape_una_competicion(
                    page, url, filtro_cat, solo_grupos_club=descubierta and (almacen is None or espejo_competicion is not None),
                    errores_grupo=run_errors, almacen=almacen, espejo=espejo_competicion,
                    grupos_verificados=grupos_verificados, solo_visibles=solo_visibles,
                )
                gran_total_partidos += tp
                total_groups_scraped += gs
                total_groups_skipped += gsk
                estado = "incompleta" if len(run_errors) > incidencias_antes else "✅"
                resultados.append((url, tp, estado, comp_carpeta, gs, gsk, None))
            except FuenteRestringida:
                raise
            except Exception as e:
                if not isinstance(e, CalendarioIncompleto):
                    recorrido_fiable = False
                logger.error(f"❌ Error en competición: {e}", exc_info=True)
                run_errors.append({"url": url, "error": str(e)})
                resultados.append((url, 0, f"❌ {e}", "", 0, 0, str(e)))
                try:
                    await page.goto("about:blank")
                    await pausa(2.0)
                except Exception:
                    pass

            if espejo_competicion is not None:
                espejo.competiciones += 1
            if comp_idx < len(urls_filtradas) - 1:
                await pausa(3.0)

        # Resumen final
        logger.info(f"\n{'═' * 60}")
        logger.info("📊 RESUMEN FINAL")
        logger.info(f"{'═' * 60}")
        for r in resultados:
            slug = r[0].rstrip("/").split("/")[-1]
            logger.info(f"  {r[2]} {slug}: {r[1]} partidos (escritos:{r[4]} skip:{r[5]})")
        logger.info(f"{'─' * 60}")
        logger.info(f"  TOTAL: {gran_total_partidos} partidos | "
                    f"grupos escritos: {total_groups_scraped} | sin cambios: {total_groups_skipped}")
        logger.info(f"{'═' * 60}")

        # Conservar el progreso de las otras competiciones, haciendo visible
        # cualquier fallo parcial tanto en scraper_runs como en el workflow.
        if almacen is not None and not gran_total_partidos:
            run_errors.append({"error": f"No se verificó ningún partido de {SEASON} en la pasada provincial."})
        if almacen is not None and not navegador_disponible():
            recorrido_fiable = False
            run_errors.append({"error": "La navegación provincial se interrumpió."})
        provincial_completa = almacen is not None and not run_errors and not solo_visibles
        if run_errors or (espejo and espejo.errores):
            run_status = "failed"

    except Exception as e:
        if isinstance(e, FuenteRestringida):
            registrar_restriccion(e.retry_after, diagnostico=e.diagnostico)
            # El siguiente filtro puede recibir un 403 dentro de la primera competición.
            # Sólo cuentan los grupos guardados íntegros antes de esa petición.
            if (almacen is not None and grupos_verificados and recorrido_fiable
                    and (solo_visibles or not run_errors)
                    and navegador_disponible()):
                indicar_salida("provincial_interrumpida")
        logger.error(f"❌ Error crítico: {e}", exc_info=True)
        run_errors.append({"error": str(e)})
        run_status = "failed"
        raise
    finally:
        if espejo:
            run_errors.extend(espejo.errores)
        _run_finalizar(
            run_id, run_status,
            comps=espejo.competiciones if espejo else len(resultados),
            groups_scraped=espejo.escritos if espejo else total_groups_scraped,
            groups_skipped=espejo.sin_cambios if espejo else total_groups_skipped,
            matches_upserted=espejo.partidos if espejo else gran_total_partidos,
            errors=run_errors,
        )
        try:
            if browser is not None:
                await browser.close()
        finally:
            if pw is not None:
                await pw.stop()

    if almacen is not None and recorrido_fiable and grupos_verificados:
        if solo_visibles:
            indicar_salida("provincial_visibles")
            logger.info("Lectura limitada sin enviar formularios: %d grupos verificados.", len(grupos_verificados))
        else:
            indicar_salida("provincial_recorrida")
    if provincial_completa:
        indicar_salida("provincial_completa")
    if run_errors:
        logger.error(f"❌ {len(run_errors)} incidencia(s); revisa el registro de ejecución.")
    return bool(run_errors)


# ─── Modo automático ─────────────────────────────────────────────────────────

async def modo_automatico(headless: bool = False, filtro_comp: Optional[str] = None, parallel: bool = False):
    """
    Lun–Vie: cada 2 horas.
    Sáb–Dom 8:00–23:59: cada 30 minutos.
    """
    logger.info("🔄 Modo automático activado")
    while True:
        try:
            await scrape_todas(filtro_comp=filtro_comp, headless=headless, parallel=parallel)
        except FuenteRestringida:
            raise
        except Exception as e:
            logger.error(f"❌ Error: {e}")

        ahora = datetime.now()
        es_finde = ahora.weekday() in (5, 6)
        if es_finde and 8 <= ahora.hour < 24:
            intervalo = 30
        elif es_finde:
            proxima = ahora.replace(hour=8, minute=0, second=0)
            if proxima <= ahora:
                proxima += timedelta(days=1)
            intervalo = int((proxima - ahora).total_seconds() / 60)
        else:
            intervalo = 120

        logger.info(f"⏰ Próxima ejecución en {intervalo} min")
        await asyncio.sleep(intervalo * 60)


# ─── CLI ─────────────────────────────────────────────────────────────────────

def main():
    global COMPETITIONS_FROM_DB
    parser = argparse.ArgumentParser(description="Scraper Baloncesto Cádiz")
    parser.add_argument("--watch", action="store_true", help="Modo automático")
    parser.add_argument("--competicion", type=str, default=None,
                        help="Filtrar por nombre de competición (busca en el slug de la URL)")
    parser.add_argument("--categoria", type=str, default=None, help="Filtrar categoría")
    parser.add_argument("--headless", action="store_true", help="Modo headless")
    parser.add_argument("--parallel", action="store_true",
                        help="Opción histórica. Las competiciones de la FAB se consultan en serie.")
    parser.add_argument("--from-db", action="store_true",
                        help="Obtener URLs de competición desde club_competitions (Supabase) "
                             "en vez de team_config.json")
    parser.add_argument("--temporada-sqlite", type=Path, metavar="ARCHIVO",
                        help="Recorrer el índice provincial de la temporada y guardar los partidos de todos los clubes en SQLite")
    parser.add_argument("--semilla-sqlite", type=Path, metavar="COPIA",
                        help="Inicializar un archivo provincial con los partidos archivados de CENTRAL")
    parser.add_argument("--espejo-central", action="store_true",
                        help="Guardar además en CENTRAL sus grupos habituales desde la misma lectura provincial")
    args = parser.parse_args()

    if args.semilla_sqlite and not args.temporada_sqlite:
        parser.error("--semilla-sqlite requiere --temporada-sqlite")
    if args.espejo_central and not args.temporada_sqlite:
        parser.error("--espejo-central requiere --temporada-sqlite")
    if args.temporada_sqlite:
        if args.from_db or args.watch or args.competicion or args.categoria:
            parser.error("--temporada-sqlite necesita una pasada completa desde el índice provincial, sin filtros, --from-db ni --watch")
        # Conservar también la pausa de las pasadas ejecutadas desde la terminal.
        ruta_pausa = Path(os.environ.setdefault("FAB_PAUSA_ARCHIVO", str(SCRIPT_DIR / ".fab-pausa.json")))
        try:
            hasta = leer_pausa(ruta_pausa)
            if hasta is not None and datetime.now(timezone.utc) < hasta:
                sys.exit(f"Consulta provincial aplazada hasta {hasta.isoformat()}.")
            from scripts.temporada_provincial import AlmacenTemporada
            with AlmacenTemporada(args.temporada_sqlite, SEASON, semilla=args.semilla_sqlite) as almacen:
                incompleta = asyncio.run(scrape_todas(args.competicion, args.categoria, args.headless,
                                                      almacen=almacen, espejo_central=args.espejo_central))
        except (FuenteRestringida, OSError, ValueError) as error:
            sys.exit(f"Temporada provincial sin completar: {error}")
        if incompleta:
            sys.exit("La pasada de calendario terminó con incidencias. Revisa el resumen de cada destino.")
        return

    # --from-db sobreescribe competitions_from_db del config para esta ejecución
    if args.from_db:
        COMPETITIONS_FROM_DB = True

    if args.watch:
        asyncio.run(modo_automatico(
            headless=args.headless,
            filtro_comp=args.competicion,
            parallel=args.parallel,
        ))
    else:
        fallo_total = asyncio.run(scrape_todas(
            filtro_comp=args.competicion,
            filtro_cat=args.categoria,
            headless=args.headless,
            parallel=args.parallel,
        ))
        if fallo_total:
            sys.exit(1)


if __name__ == "__main__":
    main()
