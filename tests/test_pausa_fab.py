import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from pausa_fab import fin_pausa, leer_pausa, registrar_restriccion


RAIZ = Path(__file__).resolve().parents[1]
AHORA = datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)


class PausaFab(unittest.TestCase):
    def test_respeta_segundos_fecha_http_y_defecto(self):
        for cabecera, delta in [(None, 14400), ("", 14400), ("inválida", 14400), ("-1", 14400),
                                (" 60 ", 60), ("0", 0), ("864000", 864000),
                                ("Thu, 10 Dec 2026 15:35:00 GMT", 300),
                                ("Thu, 10 Dec 2026 10:00:00 GMT", 0)]:
            with self.subTest(cabecera=cabecera):
                self.assertEqual(fin_pausa(cabecera, ahora=AHORA), AHORA + timedelta(seconds=delta))
        self.assertEqual(fin_pausa("9" * 100, ahora=AHORA), datetime.max.replace(tzinfo=timezone.utc))

    def test_registra_solo_la_fecha_y_preserva_la_pausa_mas_larga(self):
        with tempfile.TemporaryDirectory() as carpeta:
            ruta = Path(carpeta, ".fab-pausa.json")
            entorno = Path(carpeta, "entorno")
            with patch.dict(os.environ, {"FAB_PAUSA_ARCHIVO": str(ruta), "GITHUB_ENV": str(entorno)}, clear=True):
                larga = registrar_restriccion("172800")
                self.assertEqual(registrar_restriccion("30"), larga)
            self.assertEqual(json.loads(ruta.read_text()), {"hasta": larga.isoformat()})
            self.assertEqual(leer_pausa(ruta), larga)
            self.assertEqual(set(entorno.read_text().splitlines()), {"FAB_PAUSA_NUEVA=true"})

    def test_guardia_local_distingue_cache_fria_expirada_vigente_e_ilegible(self):
        with tempfile.TemporaryDirectory() as carpeta:
            ruta = Path(carpeta, "pausa.json")
            salida = Path(carpeta, "salida")
            env = {**os.environ, "FAB_PAUSA_ARCHIVO": str(ruta), "GITHUB_OUTPUT": str(salida)}
            for contenido, esperado in [(None, "true"), ('{"hasta":"2020-01-01T00:00:00Z"}', "true"),
                                        ('{"hasta":"2100-01-01T00:00:00Z"}', "false"),
                                        ('{"hasta":"2099-12-10"}', None), ("{}", None), ("x", None)]:
                with self.subTest(contenido=contenido):
                    if contenido is not None:
                        ruta.write_text(contenido)
                    salida.unlink(missing_ok=True)
                    resultado = subprocess.run([sys.executable, str(RAIZ / "pausa_fab.py"), "comprobar"], env=env,
                                               cwd=carpeta, capture_output=True)
                    if esperado is None:
                        self.assertNotEqual(resultado.returncode, 0)
                        self.assertFalse(salida.exists())
                    else:
                        self.assertEqual(resultado.returncode, 0)
                        self.assertEqual(salida.read_text().strip(), f"permitido={esperado}")

    @unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "requiere las utilidades del runner Linux")
    def test_indice_actions_solo_acepta_ausencia_confirmada_o_clave_valida(self):
        with tempfile.TemporaryDirectory() as carpeta:
            gh = Path(carpeta, "gh")
            gh.write_text('#!/bin/sh\nprintf "%s\\n" "$RESPUESTA"\nexit "$CODIGO"\n')
            gh.chmod(0o700)
            script = RAIZ / ".github/actions/pausa-fab/clave.sh"
            for codigo, datos, esperado in [
                (0, {"total_count": 0, "actions_caches": []}, ""),
                (0, {"total_count": 1, "actions_caches": [{"key": "fab-pausa-v1-100-1"}]}, "fab-pausa-v1-100-1"),
                (0, {"total_count": 1, "actions_caches": []}, None),
                (0, {"total_count": 1, "actions_caches": [{"key": "inesperada"}]}, None),
                (0, {"message": "servicio no disponible"}, None),
                (1, {"total_count": 0, "actions_caches": []}, None),
            ]:
                with self.subTest(codigo=codigo, datos=datos):
                    entorno = dict(os.environ, GITHUB_REPOSITORY="ejemplo/fab", GITHUB_REF="refs/heads/main",
                                   RESPUESTA=json.dumps(datos), CODIGO=str(codigo), PATH=carpeta + os.pathsep + os.environ["PATH"])
                    proceso = subprocess.run(["bash", str(script), "fab-pausa-v1-"], env=entorno, capture_output=True, text=True)
                    if esperado is None:
                        self.assertNotEqual(proceso.returncode, 0)
                    else:
                        self.assertEqual(proceso.returncode, 0)
                        self.assertEqual(proceso.stdout.strip(), esperado)
