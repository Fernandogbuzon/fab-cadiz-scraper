import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scraper_config import cargar_config

from scraper_common import (
    build_lookup_key,
    build_match_key,
    build_stable_match_key,
    competition_storage_slug,
    seasonal_match_key,
    fecha_iso,
    fecha_key,
    legacy_fecha_key,
    parse_fecha_hora,
    slugify,
)


class ScraperCommonTests(unittest.TestCase):
    def test_automatic_season_rollover_at_midnight_in_madrid_and_pinned_season(self):
        with tempfile.TemporaryDirectory() as directory:
            ruta = Path(directory) / "team_config.json"
            ruta.write_text(json.dumps({"season": "auto"}))
            for year in (2026, 2027, 2028):
                antes = datetime(year, 6, 30, 21, 59, tzinfo=timezone.utc)
                despues = datetime(year, 6, 30, 22, 0, tzinfo=timezone.utc)
                self.assertEqual(cargar_config(ruta, ahora=antes)["season"], f"{year - 1}-{year}")
                self.assertEqual(cargar_config(ruta, ahora=despues)["season"], f"{year}-{year + 1}")
            ruta.write_text(json.dumps({"season": "2023-2024"}))
            self.assertEqual(cargar_config(ruta, ahora=despues)["season"], "2023-2024")
            ruta.write_text(json.dumps({"season": "2023-2025"}))
            with self.assertRaises(ValueError):
                cargar_config(ruta)

    def test_seasonal_keys_preserve_history(self):
        self.assertEqual(
            competition_storage_slug("copa-andalucia-a", "2026-2027"),
            "copa-andalucia-a-2026-2027",
        )
        old = build_match_key("21/09/2026", "ADESA 80", "CB Cadiz", "Junior Masculino")
        new = seasonal_match_key("2026-2027", "copa-andalucia-a", "21/09/2026", "ADESA 80", "CB Cadiz", "Junior Masculino")
        self.assertNotEqual(new, old)
        self.assertNotEqual(new, seasonal_match_key("2026-2027", "copa-andalucia-b", "21/09/2026", "ADESA 80", "CB Cadiz", "Junior Masculino"))
        with self.assertRaises(ValueError):
            competition_storage_slug("copa", "2026-2028")

    def test_slugify_removes_accents_and_noise(self):
        self.assertEqual(slugify("Copa Andalucia B"), "copa-andalucia-b")
        self.assertEqual(slugify("1 Ano / Cadiz"), "1-ano-cadiz")

    def test_fecha_keys_keep_compatibility_and_canonical_lookup(self):
        self.assertEqual(legacy_fecha_key("5/4/2026"), "542026")
        self.assertEqual(fecha_key("5/4/2026"), "05042026")
        self.assertEqual(fecha_key("05/04/2026"), "05042026")

    def test_fecha_iso(self):
        self.assertEqual(fecha_iso("5/4/2026"), "2026-04-05")
        self.assertEqual(fecha_iso("05/04/2026"), "2026-04-05")
        self.assertEqual(fecha_iso("no-date"), "")
        self.assertEqual(fecha_iso("21/11/18"), "")

    def test_match_key_preserves_existing_contract(self):
        key = build_match_key("05/04/2026", "ADESA 80", "CB Cadiz", "Junior Masculino")
        self.assertEqual(key, "05042026_adesa-80_cb-cadiz_junior-masculino")

    def test_lookup_key_normalizes_date_padding(self):
        a = build_lookup_key("5/4/2026", "ADESA 80", "CB Cadiz")
        b = build_lookup_key("05/04/2026", "CB Cadiz", "ADESA 80")
        self.assertEqual(a, b)

    def test_stable_match_key_excludes_date(self):
        a = build_stable_match_key(
            "copa-andalucia-b",
            "Junior Masculino",
            "Regular",
            "Grupo A",
            "Jornada 1",
            "ADESA 80",
            "CB Cadiz",
        )
        b = build_stable_match_key(
            "copa-andalucia-b",
            "Junior Masculino",
            "Regular",
            "Grupo A",
            "Jornada 1",
            "CB Cadiz",
            "ADESA 80",
        )
        self.assertEqual(a, b)
        self.assertNotIn("2026", a)

    def test_parse_fecha_hora(self):
        dt = parse_fecha_hora("5/4/2026", "18:30")
        self.assertEqual((dt.year, dt.month, dt.day, dt.hour, dt.minute), (2026, 4, 5, 18, 30))
        self.assertEqual(parse_fecha_hora("", "").year, 2000)


if __name__ == "__main__":
    unittest.main()
