from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import scraper_competicion as calendario


class ModoProvincial(unittest.TestCase):
    def test_pausa_previa_impide_incluso_abrir_la_base(self):
        with tempfile.TemporaryDirectory() as carpeta:
            pausa = Path(carpeta) / "pausa.json"
            base = Path(carpeta) / "temporada.sqlite"
            hasta = datetime.now(timezone.utc) + timedelta(hours=12)
            pausa.write_text(json.dumps({"hasta": hasta.isoformat()}))
            with (
                patch.dict(os.environ, FAB_PAUSA_ARCHIVO=str(pausa)),
                patch.object(sys, "argv", ["scraper", "--temporada-sqlite", str(base)]),
                patch.object(calendario, "crear_browser", AsyncMock()) as navegador,
                self.assertRaisesRegex(SystemExit, "aplazada"),
            ):
                calendario.main()
            navegador.assert_not_awaited()
            self.assertFalse(base.exists())

    def test_la_temporada_se_acota_sin_ocultar_los_resultados_verificados(self):
        este = {"local": "Cádiz", "visitante": "Jerez", "jornada": "Jornada 1", "fecha": "1/7/2026"}
        otro = dict(este, fecha="30/6/2026")
        pendiente = dict(este, fecha="", jornada="Jornada 2")
        dia_jornada = dict(pendiente, jornada="Jornada 2 - 12/12/2026")
        sin_dia = dict(dia_jornada, es_resultado=True, marcador_local=60, marcador_visitante=58)
        vigente = "2026-2027"
        self.assertEqual(calendario.partidos_de_temporada([otro], vigente), ([], []))
        self.assertEqual(calendario.partidos_de_temporada([este, pendiente], vigente), ([este, pendiente], []))
        self.assertEqual(calendario.partidos_de_temporada([dia_jornada], vigente), ([dia_jornada], []))
        for inciertos in [[otro, pendiente], [sin_dia], [dict(este, fecha="31/02/2026")]]:
            filas, incidencias = calendario.partidos_de_temporada([este, *inciertos], vigente)
            self.assertEqual(filas, [este])
            self.assertTrue(incidencias)

    def test_el_modo_completo_rechaza_filtros_de_club_o_categoria(self):
        with patch.object(sys, "argv", ["scraper", "--temporada-sqlite", "local.db", "--categoria", "Junior"]), \
                self.assertRaises(SystemExit) as error:
            calendario.main()
        self.assertEqual(error.exception.code, 2)


class IndiceProvincial(unittest.IsolatedAsyncioTestCase):
    async def test_un_indice_incompleto_no_se_sustituye_por_las_cinco_urls_del_club(self):
        provincia = calendario.PROVINCE_BASE_URL
        url = provincia + "/delegacion-competicion-9988/copa"
        pagina = AsyncMock()
        pagina.url = provincia + "/"
        fuentes_incorrectas = [[], [url, provincia + "/delegacion-competicion-9989/copa"],
                               ["https://otra.test/cadiz/delegacion-competicion-9988/copa"]]
        with patch.object(calendario, "abrir_pagina", AsyncMock()):
            for urls in fuentes_incorrectas:
                pagina.eval_on_selector_all.return_value = urls
                with self.assertRaises(RuntimeError):
                    await calendario.resolver_urls_actuales(pagina, [url], provincial=True)


@unittest.skipUnless(os.environ.get("PROBAR_NAVEGADOR_FAB") == "1", "Prueba opcional de Chromium")
class TemporadaEnNavegador(unittest.TestCase):
    def test_cli_guarda_un_grupo_sin_adesa_y_respeta_una_denegacion_posterior(self):
        from playwright.async_api import async_playwright

        provincia = calendario.PROVINCE_BASE_URL
        url = provincia + "/delegacion-competicion-9988/copa-regional"
        peticiones = []
        cerrado = False
        indice = f'<a href="{url}">Copa regional</a>'
        campos = "".join(f'<select name="{campo}"><option value="1">{texto}</option></select>'
                         for campo, texto in [(calendario.DDL_CATEGORIAS, "Cadete"),
                                             (calendario.DDL_FASES, "Regular"), (calendario.DDL_GRUPOS, "A")])
        competicion = f"""<meta charset="UTF-8"><h1>Copa regional</h1>{campos}
            <div id="calendario"><header class="nombre_tabla"><h5>Jornada 1</h5></header>
            <div class="table-responsive"><table><tbody><tr>
            <td>CB Cádiz</td><td>57</td><td>54</td><td>CB Puerto Real</td>
            <td><strong>28/11/2026<br>18:00</strong></td><td>Municipal</td>
            </tr></tbody></table></div></div>"""

        async def abrir(headless):
            pw = await async_playwright().start()
            exe = shutil.which("google-chrome") or shutil.which("chromium")
            navegador = await pw.chromium.launch(executable_path=exe)
            contexto = await navegador.new_context(service_workers="block")

            async def servir(ruta):
                destino = ruta.request.url
                peticiones.append(destino)
                if destino == provincia + "/":
                    await ruta.fulfill(status=200, content_type="text/html; charset=utf-8", body=indice)
                elif destino == url:
                    await ruta.fulfill(status=403 if cerrado else 200, content_type="text/html; charset=utf-8",
                                       body="" if cerrado else competicion)
                else:
                    await ruta.abort()

            await contexto.route("**/*", servir)
            return pw, navegador, contexto, await contexto.new_page()

        with tempfile.TemporaryDirectory() as carpeta:
            base = Path(carpeta) / "provincial.sqlite"
            pausa = Path(carpeta) / "pausa.json"
            resumen = Path(carpeta) / "resumen"
            with (
                patch.dict(os.environ, FAB_PAUSA_ARCHIVO=str(pausa), GITHUB_STEP_SUMMARY=str(resumen),
                           GITHUB_ENV=str(Path(carpeta) / "entorno"), GITHUB_OUTPUT=str(Path(carpeta) / "salida")),
                patch.object(sys, "argv", ["scraper", "--temporada-sqlite", str(base), "--headless"]),
                patch.object(calendario, "COMPETICIONES", []),
                patch.object(calendario, "COMPETITIONS_FROM_DB", True),
                patch.object(calendario, "get_supabase", side_effect=AssertionError("Uso de Supabase")),
                patch.object(calendario, "crear_browser", side_effect=abrir),
                patch.object(calendario, "pausa", AsyncMock()),
            ):
                calendario.main()
                calendario.main()
                self.assertEqual(peticiones, [provincia + "/", url] * 2)
                self.assertFalse(resumen.exists())
                cerrado = True
                with redirect_stdout(StringIO()) as registro, self.assertRaisesRegex(SystemExit, "403"):
                    calendario.main()
                self.assertEqual(registro.getvalue().count("DIAGNOSTICO_FAB "), 1)
                self.assertIn("competicion 9988", resumen.read_text())
                with self.assertRaisesRegex(SystemExit, "aplazada"):
                    calendario.main()
                self.assertEqual(peticiones, [provincia + "/", url] * 3)
                with sqlite3.connect(base) as db:
                    self.assertEqual(db.execute("SELECT local, visitante, marcador_local, marcador_visitante FROM partidos").fetchall(),
                                     [("CB Cádiz", "CB Puerto Real", 57, 54)])
