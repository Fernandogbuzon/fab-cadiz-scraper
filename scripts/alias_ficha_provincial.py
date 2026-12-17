"""Coteja los nombres patrocinados de Puerto Real sin cambiar el calendario publicado."""

from collections import defaultdict

from scraper_common import slugify
from scraper_schedule import ACTIVE_STATES
from scripts.temporada_provincial import clave, texto_federativo


_A = "Comp. Copa Andalucía A"
_B = "Comp. Copa Andalucía B"
_PENYA = "CB PUERTO REAL PENYA TALENT"
_VERDE = "CB PUERTO REAL VERDE"

# Sólo Infantil Masculino de la Copa Andalucía A comparte antecedentes entre
# dos fases con el mismo patrocinador.
_ALIAS_2026_27 = (
    ("Daikin CB Puerto Real Penya Talent", _PENYA, (
        clave(_A, "Cadete Masculino", "REGULAR", "ÚNICO"),
    )),
    ("El Camarote del Capitán CB Puerto Real Penya Talent", _PENYA, (
        clave(_A, "Infantil Masculino", "REGULAR", "ÚNICO"),
        clave(_A, "Infantil Masculino", "COPA DELEGACIÓN", "GRUPO B"),
    )),
    ("Cash Fresh CB Puerto Real Penya Talent", _PENYA, (
        clave(_A, "Minibasket Masculino", "REGULAR", "ÚNICO"),
    )),
    ("Tu colada perfecta CB Puerto Real (V)", _VERDE, (
        clave(_B, "Cadete Mixto", "1ª FASE", "GRUPO A"),
    )),
    ("Atridel CB Puerto Real (V)", _VERDE, (
        clave(_B, "Infantil Masculino", "1ª FASE", "GRUPO B"),
    )),
)


def _nombres_puerto_real(partidos):
    # La búsqueda amplia sólo sirve para descartar ambigüedades. La aceptación
    # requiere coincidencia literal con el nombre de la lista anterior.
    return {p[lado] for p in partidos for lado in ("local", "visitante") if "puerto-real" in slugify(p[lado])}


def _por_jornada_y_equipo(partidos):
    indice = defaultdict(list)
    for ronda, partido in partidos:
        for lado in ("local", "visitante"):
            indice[ronda, slugify(partido[lado])].append(partido)
    return indice


def _cotejar(db, por_grupo, patrocinado, anterior, grupos):
    rivales_confirmados = set()
    propuestas = {}
    for grupo in grupos:
        filas = por_grupo[grupo]
        nombres = _nombres_puerto_real(f for _, _, _, f in filas)
        if not nombres:
            continue
        calendario = db.execute(
            """SELECT e.*, g.url FROM encuentros e JOIN grupos g ON g.id=e.group_id WHERE g.clave=?""",
            (grupo,),
        ).fetchall()
        if nombres != {patrocinado} or _nombres_puerto_real(calendario) != {anterior}:
            return {}

        anteriores = _por_jornada_y_equipo((p["ronda"], p) for p in calendario)
        actuales = _por_jornada_y_equipo((ronda, f) for _, ronda, _, f in filas)
        propuestas_grupo = {}
        grupo_acreditado = False
        for indice, ronda, dia, fila in filas:
            if patrocinado not in (fila["local"], fila["visitante"]):
                continue
            lado, rival = ("local", "visitante") if fila["local"] == patrocinado else ("visitante", "local")
            # Ambos equipos deben tener un solo encuentro en la jornada en ambas fuentes.
            if any(len(indice_jornada[ronda, slugify(equipo)]) != 1
                   for indice_jornada, nombre in ((anteriores, anterior), (actuales, patrocinado))
                   for equipo in (nombre, fila[rival])):
                return {}
            partido = anteriores[ronda, slugify(anterior)][0]
            if (partido[lado] != anterior or partido["url"] not in (None, fila["url_competicion"])
                    or any(texto_federativo(partido[k]) != texto_federativo(fila[k]) for k in ("jornada", rival))):
                return {}
            cerrado = partido["origen_marcador"] is not None
            if cerrado and any(partido[k] != fila[k] for k in ("marcador_local", "marcador_visitante")):
                return {}
            if dia != partido["fecha_iso"]:
                continue
            if cerrado and partido["estado"] == "finalizado":
                grupo_acreditado = True
                rivales_confirmados.add(slugify(fila[rival]))
            elif cerrado or partido["estado"] not in ACTIVE_STATES:
                continue
            propuestas_grupo[indice] = {**fila, lado: anterior}
        if grupo_acreditado:
            propuestas.update(propuestas_grupo)
    return propuestas if len(rivales_confirmados) >= 2 else {}


def resolver_alias(db, temporada, filas):
    """Devuelve copias por índice de validar_lote. Exige dos rivales ya
    confirmados en la categoría y al menos un acta idéntica en cada grupo.
    """
    if temporada != "2026-2027" or [r[0] for r in db.execute("SELECT nombre FROM temporada")] != [temporada]:
        return {}
    por_grupo = defaultdict(list)
    for indice, (grupo, ronda, _, _, dia, fila) in enumerate(filas):
        por_grupo[grupo].append((indice, ronda, dia, fila))
    resultado = {}
    for alias in _ALIAS_2026_27:
        resultado.update(_cotejar(db, por_grupo, *alias))
    return resultado
