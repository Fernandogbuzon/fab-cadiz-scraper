"""Configuración compartida por los trabajos de calendario y resultados."""
import json
import re
from datetime import datetime
from pathlib import Path

from scraper_schedule import MADRID


def limites_temporada(temporada: str) -> tuple[str, str]:
    """Intervalo ISO del 1 de julio al 1 de julio siguiente (final excluido)."""
    if not isinstance(temporada, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{4}", temporada):
        raise ValueError("season debe tener formato YYYY-YYYY o ser auto")
    inicio, fin = temporada.split("-")
    if int(fin) != int(inicio) + 1:
        raise ValueError("season debe abarcar dos años consecutivos")
    return f"{inicio}-07-01", f"{fin}-07-01"


def temporada_actual(ahora: datetime | None = None) -> str:
    local = ahora.astimezone(MADRID) if ahora is not None else datetime.now(MADRID)
    inicio = local.year if local.month >= 7 else local.year - 1
    return f"{inicio}-{inicio + 1}"


def cargar_config(ruta: Path = Path(__file__).with_name("team_config.json"), *, ahora: datetime | None = None) -> dict:
    if not ruta.exists():
        raise FileNotFoundError(f"No se encontró {ruta}. Copia team_config.example.json a team_config.json.")
    config = json.loads(ruta.read_text(encoding="utf-8"))
    if config["season"] == "auto":
        config["season"] = temporada_actual(ahora)
    limites_temporada(config["season"])
    confirmadas = config.get("competition_season_overrides", {})
    if not isinstance(confirmadas, dict):
        raise ValueError("competition_season_overrides debe asociar URLs de competición a temporadas")
    for temporada in confirmadas.values():
        limites_temporada(temporada)
    return config
