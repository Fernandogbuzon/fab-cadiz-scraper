"""Lightweight, paginated result detection; requires only the Python stdlib.

The workflow and the browser scraper use the same snapshot and scheduling policy.
No credentials are written to the snapshot or logs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from scraper_schedule import MADRID, parse_timestamp, pending_matches, retry_window_overlaps, utc_now

SCRIPT_DIR = Path(__file__).resolve().parent
PAGE_SIZE = 500
SNAPSHOT_TTL = timedelta(minutes=15)
MATCH_SELECT = (
    "match_key,fecha,hora,local,visitante,estado,es_resultado,group_id,competition_id,"
    "competitions!inner(season),"
    "comp_groups!inner(phase,name,comp_categories!inner(slug,competitions!inner(slug,url)))"
)


class CentralRestringida(RuntimeError):
    """El proveedor ha denegado el servicio al proyecto CENTRAL."""


def read_page(table: str, params: dict[str, str], *, count: bool = False) -> tuple[list[dict], str]:
    base = (os.environ.get("CENTRAL_SUPABASE_URL") or os.environ.get("SUPABASE_URL") or "").strip()
    key = (os.environ.get("CENTRAL_SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY") or "").strip()
    if not base or not key:
        raise RuntimeError("Supabase no configurado para detectar resultados")
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    if count:
        headers["Prefer"] = "count=exact"
    request = Request(f"{base.rstrip('/')}/rest/v1/{table}?{urlencode(params)}", headers=headers)
    try:
        with urlopen(request, timeout=20) as response:
            page = json.load(response)
            content_range = response.headers.get("Content-Range", "")
    except HTTPError as error:
        if error.code != 402:
            raise
        with error:
            cuota = b"exceed_egress_quota" in error.read(4096)
        detalle = "cuota de transferencia agotada" if cuota else "servicio restringido"
        raise CentralRestringida(f"Supabase CENTRAL: {detalle} (HTTP 402).") from None
    if not isinstance(page, list):
        raise RuntimeError(f"Respuesta inesperada al consultar {table}")
    return page, content_range


def comprobar_central() -> None:
    """Prueba la misma Data API del scraper sin descargar ni contar partidos."""
    read_page("matches", {"select": "match_key", "limit": "0"})


def elegir_destino_calendario() -> None:
    """Un 402 del almacén habilita una captura provincial en la misma pasada."""
    try:
        comprobar_central()
        destino = "central"
    except CentralRestringida as error:
        print(error)
        destino = "temporada-provincial-sqlite"
    print(f"Destino de esta pasada de calendario: {destino}.")
    if salida := os.environ.get("GITHUB_OUTPUT"):
        with open(salida, "a", encoding="utf-8") as archivo:
            archivo.write(f"destino={destino}\n")


def rest_rows(table: str, params: dict[str, str]) -> list[dict]:
    """Read every page with a stable ordering, rather than silently stopping at 1000."""
    rows = []
    offset = 0
    while True:
        page, content_range = read_page(table, {
            **params, "order": "match_key.asc", "limit": str(PAGE_SIZE), "offset": str(offset),
        }, count=True)
        rows.extend(page)
        offset += len(page)
        total = content_range.rsplit("/", 1)[-1]
        if not page or (total.isdigit() and offset >= int(total)):
            return rows
        # Without a total, an empty page still terminates even if the API's
        # configured maximum is smaller than our requested page size.


def fetch_context(cfg: dict, now=None) -> tuple[list[dict], dict]:
    now = parse_timestamp(now) if now is not None else utc_now()
    if now is None:
        raise ValueError("now debe ser una fecha válida")
    local_now = now.astimezone(MADRID)
    lookback = timedelta(hours=cfg.get("retry_window_hours", 24) + cfg.get("match_duration_hours", 1))
    params = {
        "select": MATCH_SELECT,
        "es_resultado": "eq.false",
        # A timed search needs H:MM. Untimed fixtures still go through the full calendar.
        "hora": "like.*:*",
        "estado": "in.(proximo,en_curso,esperando_resultado)",
        "competitions.season": f"eq.{cfg['season']}",
        "and": f"(fecha_iso.gte.{(now - lookback).astimezone(MADRID).date().isoformat()},fecha_iso.lte.{local_now.date().isoformat()})",
    }
    if not cfg.get("watch_all_clubs", False):
        team = cfg["team_name"].split()[0]
        params["or"] = f"(local.ilike.*{team}*,visitante.ilike.*{team}*)"
    matches = rest_rows("matches", params)
    if not matches:
        return [], {}
    retries = {}
    snapshot_end = now + SNAPSHOT_TTL
    keys = sorted({match["match_key"] for match in matches if retry_window_overlaps(match, cfg, now, snapshot_end)})
    # Bound URL length; seasonal keys can be several hundred characters long.
    for index in range(0, len(keys), 20):
        quoted = [json.dumps(key, ensure_ascii=False) for key in keys[index:index + 20]]
        for row in rest_rows("scraper_retries", {
            "select": "match_key,intento,ultimo", "match_key": f"in.({','.join(quoted)})",
        }):
            retries[row["match_key"]] = {"intentos": row["intento"], "ultimo": row["ultimo"]}
    return matches, retries


def load_context(cfg: dict) -> tuple[list[dict], dict]:
    """Reuse the precheck while dependencies install, but never an old/local run."""
    snapshot_path = os.environ.get("SCRAPER_PENDING_FILE")
    if snapshot_path and Path(snapshot_path).exists():
        snapshot = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
        created = parse_timestamp(snapshot.get("created_at"))
        if created and timedelta(0) <= utc_now() - created < SNAPSHOT_TTL and snapshot.get("config") == cfg:
            return snapshot["matches"], snapshot["retries"]
    return fetch_context(cfg)


def main(*, respaldo_provincial=False) -> None:
    cfg = json.loads((SCRIPT_DIR / "team_config.json").read_text(encoding="utf-8"))
    now = utc_now()
    output = os.environ.get("GITHUB_OUTPUT")
    try:
        matches, retries = fetch_context(cfg, now)
    except CentralRestringida as error:
        if not respaldo_provincial:
            raise
        temporada = cfg["season"]
        if not re.fullmatch(r"[0-9]{4}-[0-9]{4}", temporada):
            raise ValueError("Temporada de la edición provincial inválida.")
        print(f"{error} Se comprobarán los pendientes de la edición provincial.")
        if output:
            with open(output, "a", encoding="utf-8") as handle:
                handle.write(f"destino=temporada-provincial-sqlite\ntemporada={temporada}\n")
        return
    due = pending_matches(matches, retries, cfg, now)
    print(f"Hora Madrid: {now.astimezone(MADRID):%d/%m/%Y %H:%M}; candidatos: {len(matches)}; pendientes: {len(due)}")
    for match in due:
        print(f"  Intento {match['intento']}: {match['local']} - {match['visitante']} ({match['fecha']} {match['hora']})")
    snapshot_path = os.environ.get("SCRAPER_PENDING_FILE")
    if due and snapshot_path:
        Path(snapshot_path).write_text(json.dumps({
            "created_at": now.isoformat(), "config": cfg, "matches": matches, "retries": retries,
        }, ensure_ascii=False), encoding="utf-8")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            if respaldo_provincial:
                handle.write("destino=central\n")
            handle.write(f"pendientes={'true' if due else 'false'}\nnum={len(due)}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Comprobar la base federativa y detectar resultados pendientes.")
    modo = parser.add_mutually_exclusive_group()
    modo.add_argument("--comprobar-central", action="store_true", help="Comprobar sólo el acceso a CENTRAL.")
    modo.add_argument("--destino-calendario", action="store_true", help="Elegir el almacén de la pasada general.")
    modo.add_argument("--respaldo-provincial", action="store_true", help="Usar la edición provincial si CENTRAL responde 402.")
    try:
        args = parser.parse_args()
        if args.destino_calendario:
            elegir_destino_calendario()
        elif args.comprobar_central:
            comprobar_central()
        else:
            main(respaldo_provincial=args.respaldo_provincial)
    except CentralRestringida as error:
        raise SystemExit(str(error))
