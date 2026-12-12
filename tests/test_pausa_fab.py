from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fab_navegacion import comprobar_acceso, FuenteRestringida
from pausa_fab import fin_pausa, leer_pausa, registrar_restriccion


RAIZ = Path(__file__).resolve().parents[1]
AHORA = datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)


class PausaFab(unittest.TestCase):
    def test_solo_publica_indicaciones_normalizadas_y_referencias_validas(self):
        casos = [
            (401, "secreto", "inválido", "autenticacion"),
            (403, "", "ausente", "acceso_denegado"),
            (429, " 90 ", "90 s", "limite_solicitudes"),
            (503, "Thu, 10 Dec 2026 15:35:00 GMT", "2026-12-10T15:35:00+00:00", "no_disponible"),
        ]
        for codigo, espera, indicacion, senal in casos:
            with self.subTest(codigo=codigo), tempfile.TemporaryDirectory() as carpeta:
                cabeceras = {"CF-Ray": "8a123456789abcde-MAD\n::warning::secreto", "X-Request-ID": "secreto",
                             "Retry-After": espera, "Authorization": "secreto", "CF-Error-Code": "secreto"}
                respuesta = SimpleNamespace(status=codigo, headers=cabeceras,
                                            url="https://fab.test/cadiz/delegacion-competicion-1/secreto?q=secreto")
                with self.assertRaises(FuenteRestringida) as error:
                    comprobar_acceso(respuesta)
                ruta = Path(carpeta, "resumen")
                with (patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(ruta)}, clear=True),
                      redirect_stdout(StringIO()) as registro):
                    registrar_restriccion(error.exception.retry_after, diagnostico=error.exception.diagnostico)
                texto = registro.getvalue()
                self.assertNotIn("secreto", texto + ruta.read_text())
                datos = json.loads(texto.split("DIAGNOSTICO_FAB ")[1])
                self.assertEqual(datos["retry_after"], indicacion)
                self.assertEqual(datos["senal"], senal)
                self.assertFalse({"cf_ray", "x_request_id", "cf_error_code"}.intersection(datos))

    def test_un_resumen_inaccesible_no_impide_la_pausa(self):
        respuesta = SimpleNamespace(status=403, url="https://fab.test/cadiz/", headers={"cf-error-code": "1020"})
        with self.assertRaises(FuenteRestringida) as error:
            comprobar_acceso(respuesta)
        datos = error.exception.diagnostico
        self.assertEqual(datos["recurso"], "indice")
        self.assertEqual(datos["cf_error_code"], 1020)
        with tempfile.TemporaryDirectory() as carpeta:
            ruta = Path(carpeta, "pausa")
            entorno = {"FAB_PAUSA_ARCHIVO": str(ruta), "GITHUB_STEP_SUMMARY": carpeta}
            with patch.dict(os.environ, entorno, clear=True), redirect_stdout(StringIO()) as registro:
                hasta = registrar_restriccion(None, diagnostico=datos)
                self.assertEqual(leer_pausa(ruta), hasta)
                self.assertIn("DIAGNOSTICO_FAB ", registro.getvalue())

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
            env = {**os.environ, "FAB_PAUSA_ARCHIVO": str(ruta), "GITHUB_OUTPUT": str(salida),
                   "GITHUB_STEP_SUMMARY": str(Path(carpeta, "resumen"))}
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
