"""Shared helpers for the FAB Cadiz scrapers.

Keep these functions pure: they are used by both the full calendar scraper and
the targeted results scraper, so changes here affect the DB matching contract.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime


CONTACTO = re.compile(r"@|(?:https?://|www\.|tel:|mailto:)|(?<!\d)(?:\+34[ -]?)?[6789](?:[ .-]?\d){8}(?!\d)", re.I)


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFD", text or "")
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^\w\s-]", "", text).strip().lower()
    return re.sub(r"[-\s]+", "-", text)


def fecha_key(fecha: str) -> str:
    """Return DDMMYYYY with zero-padded day/month when possible."""
    parts = (fecha or "").split("/")
    if len(parts) == 3:
        return f"{parts[0].zfill(2)}{parts[1].zfill(2)}{parts[2]}"
    return (fecha or "").replace("/", "")


def _etiqueta_estado(texto: str) -> str:
    texto = re.sub(r"[\s_-]+", " ", texto.strip().casefold())
    return re.sub(r"^estado(?: del partido)?(?:\s*:\s*|\s+)", "", texto)


def sin_resultado_definitivo(estados) -> bool:
    patron = (r"^(?:(?:partido|encuentro|resultado|marcador)\s+)?"
              r"(?:cancelad[oa]|aplazad[oa]|suspendid[oa]|en juego|en curso|en directo|"
              r"en vivo|descanso|provisional|parcial|sin finalizar|no finalizado|pendiente|"
              r"programad[oa]|pr[oó]xim[oa])\b")
    return any(re.match(patron, _etiqueta_estado(estado)) for estado in estados)


def marcador_confirmado(partido: dict) -> bool:
    """Un 0–0 sólo es definitivo si la FAB declara el cierre en la misma fila."""
    local, visitante = partido.get("marcador_local"), partido.get("marcador_visitante")
    return bool(partido.get("es_resultado") is True
                and all(type(valor) is int and 0 <= valor <= 999 for valor in (local, visitante))
                and not sin_resultado_definitivo([partido.get("estado") or ""])
                and (local or visitante or partido.get("finalizado_explicito") is True))


def con_marcador_validado(partido: dict) -> dict:
    if marcador_confirmado(partido):
        return partido
    return {**partido, "es_resultado": False, "marcador_local": None, "marcador_visitante": None}


def legacy_fecha_key(fecha: str) -> str:
    """Existing match_key date component. Do not change without migration."""
    return (fecha or "").replace("/", "")


def fecha_iso(fecha: str) -> str:
    """Convert DD/MM/YYYY or D/M/YYYY to YYYY-MM-DD. Return '' if invalid."""
    parts = (fecha or "").split("/")
    if len(parts) != 3 or not re.fullmatch(r"\d{4}", parts[2]):
        return ""
    try:
        d, m, y = (int(parts[0]), int(parts[1]), int(parts[2]))
        return datetime(y, m, d).date().isoformat()
    except ValueError:
        return ""


def es_equipo_del_club(nombre: str, club: str) -> bool:
    """Identifica la marca completa, también en ADESA80 o ADESA-80 VERDE."""
    tokens = re.findall(r"[^\W\d_]+|\d+", slugify(club))
    if not tokens:
        return False
    patron = r"[\W_]*".join(map(re.escape, tokens))
    return bool(re.search(rf"(?<!\w){patron}(?!\w)", slugify(nombre)))


def equipos_key(local: str, visitante: str) -> str:
    return "_".join(sorted([slugify(local), slugify(visitante)]))


def build_match_key(fecha: str, local: str, visitante: str, categoria: str) -> str:
    """Current DB key format, intentionally preserved for compatibility."""
    return f"{legacy_fecha_key(fecha)}_{equipos_key(local, visitante)}_{slugify(categoria)}"


def build_stable_match_key(
    competition_slug: str,
    category: str,
    phase: str,
    group: str,
    jornada: str,
    local: str,
    visitante: str,
) -> str:
    """Date-independent key for future migrations and cross-app reconciliation."""
    parts = [
        slugify(competition_slug),
        slugify(category),
        slugify(phase),
        slugify(group),
        slugify(jornada),
        equipos_key(local, visitante),
    ]
    return "_".join(p for p in parts if p)


def competition_storage_slug(base_slug: str, season: str) -> str:
    """Identidad de una competición por temporada, sin reutilizar la histórica."""
    if not re.fullmatch(r"\d{4}-\d{4}", season):
        raise ValueError("season debe tener formato YYYY-YYYY")
    start, end = map(int, season.split("-"))
    if end != start + 1:
        raise ValueError("season debe abarcar dos años consecutivos")
    return f"{slugify(base_slug)}-{season}"


def seasonal_match_key(
    season: str, competition_slug: str, fecha: str, local: str, visitante: str, categoria: str
) -> str:
    """Evita que un partido nuevo sobrescriba otro de una temporada anterior."""
    return f"{season}_{slugify(competition_slug)}_{build_match_key(fecha, local, visitante, categoria)}"


def build_lookup_key(fecha: str, local: str, visitante: str) -> str:
    """Canonical lookup key for matching web rows to DB rows."""
    return f"{fecha_key(fecha)}_{equipos_key(local, visitante)}"


def parse_fecha_hora(fecha: str, hora: str = "") -> datetime:
    """Parse scraper date/time into a naive local datetime."""
    try:
        d, m, y = fecha.split("/")
        dt = datetime(int(y), int(m), int(d))
        if hora and ":" in hora:
            h, mi = hora.split(":")[:2]
            return dt.replace(hour=int(h), minute=int(mi))
        return dt.replace(hour=12, minute=0)
    except Exception:
        return datetime(2000, 1, 1)


async def extraer_partidos_pagina(page, *, calendario_guardado=None) -> list[dict]:
    """Lee el DOM visible o un calendario local en un documento inerte sin navegar."""
    partidos = await page.evaluate("""
        guardado => {
            const resultados = [];
            const fuente = guardado === null ? document : new DOMParser().parseFromString(guardado, 'text/html');
            const calendarioTab = fuente.getElementById('calendario');
            if (!calendarioTab) throw new Error('La FAB no devolvió el calendario del grupo');

            const headers = calendarioTab.querySelectorAll('header.nombre_tabla');

            headers.forEach(header => {
                const h5 = header.querySelector('h5');
                if (!h5 && header.querySelector('h4')?.textContent.trim().toUpperCase() === 'CALENDARIO') return;
                if (!h5) throw new Error('Jornada sin cabecera en el calendario FAB');
                const jornadaText = h5.textContent.trim().replace(/\\s+/g, ' ');

                let tc = header.nextElementSibling;
                while (tc && !tc.matches('.table-responsive, header.nombre_tabla')) tc = tc.nextElementSibling;

                const tabla = tc?.matches('.table-responsive') && tc.querySelector('table');
                if (!tabla) throw new Error('Jornada sin tabla en el calendario FAB');

                tabla.querySelectorAll('tbody tr').forEach(fila => {
                    const c = fila.querySelectorAll('td');
                    if (c.length < 6) throw new Error('Fila incompleta en el calendario FAB');

                    const local = c[0].textContent.trim();
                    const ptL = c[1].textContent.trim();
                    const ptV = c[2].textContent.trim();
                    const visitante = c[3].textContent.trim();

                    if (!local || !visitante) throw new Error('Partido sin equipos en el calendario FAB');

                    const strong = c[4].querySelector('strong');
                    let fecha = '', hora = '';
                    if (strong) {
                        const parts = strong.innerHTML.split(/<br\\s*\\/?>/);
                        fecha = (parts[0] || '').replace(/"/g, '').trim();
                        if (parts[1]) hora = parts[1].replace(/"/g, '').trim();
                    }

                    const pabellon = c[5] ? c[5].textContent.trim() : '';
                    const puntos = texto => {
                        if (/^[0-9]{1,3}$/.test(texto)) return Number(texto);
                        if (/[0-9]/.test(texto)) throw new Error('Marcador ilegible en el calendario FAB');
                        return null;
                    };
                    const ml = puntos(ptL);
                    const mv = puntos(ptV);

                    if ((ml === null) !== (mv === null)) throw new Error('Marcador incompleto en el calendario FAB');

                    const estados = [fila, ...fila.querySelectorAll('[data-estado], [aria-label], [title], [class]')].flatMap(el => [
                        el.getAttribute('data-estado'), el.getAttribute('aria-label'), el.getAttribute('title'),
                        el.matches('.estado, .estado-partido, .estado_partido') ? el.textContent : null, ...el.classList,
                    ]).filter(Boolean);
                    for (const celda of Array.from(c).slice(6)) estados.push(celda.textContent);
                    resultados.push({
                        local, visitante,
                        marcador_local: ml, marcador_visitante: mv,
                        fecha, hora, pabellon,
                        es_resultado: ml !== null && mv !== null,
                        jornada: jornadaText,
                        estados,
                    });
                });
            });

            return resultados;
        }
    """, calendario_guardado)
    for partido in partidos:
        estados = partido.pop("estados")
        if sin_resultado_definitivo(estados):
            partido["es_resultado"] = False
        elif partido["marcador_local"] == partido["marcador_visitante"] == 0 and any(
            _etiqueta_estado(e) in {"finalizado", "partido finalizado", "resultado final"} for e in estados
        ):
            partido["finalizado_explicito"] = True
    return [con_marcador_validado(p) for p in partidos]
