import asyncio
import os
import shutil
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import scraper_competicion


class DropdownEfficiencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_index_discovers_new_provincial_competitions_and_renews_ids(self):
        base = scraper_competicion.PROVINCE_BASE_URL
        page = AsyncMock()
        page.on = MagicMock()
        page.remove_listener = MagicMock()
        page.goto.return_value = SimpleNamespace(status=200, url=base + "/", headers={})
        page.title.return_value = "Delegación de Cádiz"
        page.locator = MagicMock()
        page.locator.return_value.count = AsyncMock(return_value=0)
        page.eval_on_selector_all.return_value = [
            "/cadiz/delegacion-competicion-2/copa", "/cadiz/delegacion-competicion-3/premini",
            "/cadiz/delegacion-competicion-3/premini#calendario",
            "/malaga/delegacion-competicion-4/otra", "https://otro.test/cadiz/delegacion-competicion-5/otra",
        ]
        with patch.dict(scraper_competicion._CFG, discover_club_competitions=True):
            urls = await scraper_competicion.resolver_urls_actuales(page, [base + "/delegacion-competicion-1/copa"])
        self.assertEqual(urls, [base + "/delegacion-competicion-2/copa", base + "/delegacion-competicion-3/premini"])

    async def test_el_indice_denegado_no_devuelve_urls_alternativas(self):
        base = scraper_competicion.PROVINCE_BASE_URL + "/"
        for estado, cabeceras in [(401, {}), (403, {}), (429, {"Retry-After": "7200"}),
                                  (503, {"Retry-After": "7200"}), (200, {"cf-mitigated": "challenge"})]:
            with self.subTest(estado=estado, cabeceras=cabeceras):
                page = AsyncMock()
                page.on = MagicMock()
                page.remove_listener = MagicMock()
                page.goto.return_value = SimpleNamespace(status=estado, headers=cabeceras, url=base)
                with self.assertRaises(scraper_competicion.FuenteRestringida) as error:
                    await scraper_competicion.resolver_urls_actuales(page, [base + "delegacion-competicion-1/copa"])
                self.assertEqual(error.exception.retry_after, cabeceras.get("Retry-After"))
                page.goto.assert_awaited_once()
                page.wait_for_selector.assert_not_awaited()

    def test_discovery_preserves_both_squads_and_excludes_unrelated_names_and_old_dates(self):
        partidos = [
            {"fecha": "21/11/2026", "local": "ADESA 80 VERDE", "visitante": "ADESA80 BLANCO"},
            {"fecha": "21/11/2025", "local": "ADESA 80 ROJO", "visitante": "CB Cádiz"},
            {"fecha": "21/11/2026", "local": "ADESA 800", "visitante": "OTRADESA 80"},
        ]
        self.assertEqual(scraper_competicion.nombres_club_del_grupo(partidos, True), {"ADESA 80 VERDE", "ADESA80 BLANCO"})

    def test_alias_registration_preserves_primary_alias_and_is_retryable(self):
        sb = MagicMock()
        clubs, aliases = MagicMock(), MagicMock()
        sb.table.side_effect = {"clubs": clubs, "club_team_aliases": aliases}.__getitem__
        clubs.select.return_value.eq.return_value.eq.return_value.single.return_value.execute.return_value.data = {"id": "club"}
        known = set()
        execute = aliases.upsert.return_value.execute
        execute.side_effect = [RuntimeError("offline"), None]
        with patch.object(scraper_competicion, "get_supabase", return_value=sb):
            with self.assertRaises(RuntimeError):
                scraper_competicion.registrar_aliases_club({"ADESA 80 A", "ADESA 80 B"}, known)
            self.assertEqual(known, set())
            scraper_competicion.registrar_aliases_club({"ADESA 80 A", "ADESA 80 B"}, known)
            scraper_competicion.registrar_aliases_club({"ADESA 80 B"}, known)
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(aliases.upsert.call_args.args[0], [
            {"club_id": "club", "team_name": "ADESA 80 A"}, {"club_id": "club", "team_name": "ADESA 80 B"},
        ])
        self.assertTrue(aliases.upsert.call_args.kwargs["ignore_duplicates"])

    def make_page(self, selected):
        page = MagicMock()
        page.url = "https://fab.test/competicion"
        page.wait_for_selector = AsyncMock()
        page.locator.return_value.select_option = AsyncMock()
        page.locator.return_value.input_value = AsyncMock(return_value=selected)
        page.locator.return_value.wait_for = AsyncMock()
        page.locator.return_value.count = AsyncMock(return_value=0)
        page.wait_for_load_state = AsyncMock()
        page.title = AsyncMock(return_value="Competición")
        return page

    async def test_current_selection_does_not_wait_for_a_navigation(self):
        # One-option categories and the first phase/group already have this value.
        page = self.make_page("selected")
        result = await scraper_competicion.seleccionar_dropdown(page, "select", "categories", "selected")

        self.assertTrue(result)
        page.expect_navigation.assert_not_called()
        page.locator.return_value.select_option.assert_not_awaited()

    async def test_changed_selection_still_waits_for_aspnet_postback(self):
        page = self.make_page("old")
        page.locator.return_value.input_value.side_effect = ["old", "new"]
        respuesta = asyncio.get_running_loop().create_future()
        respuesta.set_result(SimpleNamespace(status=200, headers={}, url=page.url))
        page.expect_navigation.return_value.__aenter__.return_value = SimpleNamespace(value=respuesta)
        result = await scraper_competicion.seleccionar_dropdown(page, "select", "categories", "new")

        self.assertTrue(result)
        page.expect_navigation.assert_called_once()
        page.locator.return_value.select_option.assert_awaited_once_with("new")


@unittest.skipUnless(os.environ.get("PROBAR_NAVEGADOR_FAB") == "1", "Prueba opcional de Chromium")
class PostbackEnNavegador(unittest.IsolatedAsyncioTestCase):
    async def test_postback_denegado_se_detiene_con_la_primera_respuesta(self):
        from playwright.async_api import async_playwright
        from fab_navegacion import abrir_pagina, seleccionar_dropdown, FuenteRestringida

        url = "https://fab.test/cadiz/delegacion-competicion-2740/copa"
        referencia = "8a123456789abcde-MAD"
        casos = [
            (429, "", {}, "limite_solicitudes"),
            (403, "", {"CF-Mitigated": "challenge"}, "verificacion_indicada"),
            (200, "<title>Just a moment...</title>", {}, "verificacion_html"),
            (200, '<title>Verificación</title><form id="challenge-form"></form>', {}, "verificacion_html"),
        ]
        formulario = """<title>Competición</title><form method="post">
            <select name="grupo" onchange="this.form.submit()">
            <option value="A">A</option><option value="B">B</option></select></form>"""
        async with async_playwright() as pw:
            ejecutable = shutil.which("google-chrome") or shutil.which("chromium")
            navegador = await pw.chromium.launch(executable_path=ejecutable)
            try:
                for estado, cuerpo, cabeceras, senal in casos:
                    with self.subTest(estado=estado, cuerpo=cuerpo):
                        pagina = await navegador.new_page()
                        peticiones = []
                        async def respuesta(ruta):
                            peticion = ruta.request
                            if peticion.url != url:
                                await ruta.abort()
                                return
                            peticiones.append(peticion.method)
                            if peticion.method == "GET":
                                await ruta.fulfill(status=200, content_type="text/html", body=formulario)
                            else:
                                await ruta.fulfill(status=estado, content_type="text/html", body=cuerpo,
                                                   headers={"CF-Ray": referencia, **cabeceras})
                        await pagina.route("**/*", respuesta)
                        await abrir_pagina(pagina, url)
                        with self.assertRaises(FuenteRestringida) as error:
                            await seleccionar_dropdown(pagina, "select", "grupo", "B")
                        self.assertEqual(peticiones, ["GET", "POST"])
                        diagnostico = error.exception.diagnostico
                        self.assertEqual(diagnostico["metodo"], "POST")
                        self.assertEqual(diagnostico["http"], estado)
                        self.assertEqual(diagnostico["recurso"], "competicion")
                        self.assertEqual(diagnostico["senal"], senal)
                        self.assertEqual(diagnostico["cf_ray"], referencia)
                        await pagina.close()
            finally:
                await navegador.close()


if __name__ == "__main__":
    unittest.main()
