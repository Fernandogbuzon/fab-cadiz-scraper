import os
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import preparar_ficha_club as herramienta
from tests.test_marcadores_club import HTML_FICHA


class PrepararFicha(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("PROBAR_NAVEGADOR_FAB") == "1", "requiere Chromium instalado")
    def test_preparador_local_entrega_solo_la_seleccion_al_flujo_manual(self):
        from playwright.sync_api import sync_playwright
        from tests.test_copia_ficha_club import CONFIG, PARTIDO, ficha, fila

        titulo = "Resultados ADESA 80 - Federación Andaluza de Baloncesto - Delegación de Cádiz"
        filas = fila("Rival") + fila("Cero", "0", "0") + fila("En curso").replace("<tr>", '<tr data-estado="En juego">')
        pagina = f'<title>{titulo}</title><form id="aspnetForm">{ficha(filas)}</form>'
        pagina += '<img src="https://invalid.test/foto"><script>document.title="externo"</script>'
        peticiones = []
        with sync_playwright() as pw:
            navegador = pw.chromium.launch(channel=os.environ.get("FAB_CANAL_NAVEGADOR"))
            try:
                pestaña = navegador.new_page(offline=True, viewport={"width": 390, "height": 844})
                pestaña.goto(Path(herramienta.__file__).with_name("preparar-ficha.html").resolve().as_uri())
                pestaña.on("request", lambda r: peticiones.append(r.url))
                selector = pestaña.locator("#archivo")
                selector.set_input_files({"name": "oficial.html", "mimeType": "text/html", "buffer": pagina.encode()})
                pestaña.locator("#filas input").check(timeout=3000)
                self.assertEqual(pestaña.locator("#filas input").count(), 1)
                fragmento = pestaña.locator("#fragmento").input_value()
                self.assertNotRegex(fragmento, r"script|foto|En curso|Cero")
                lote, omitidos = herramienta.preparar_lote(fragmento, [PARTIDO], CONFIG)
                self.assertEqual((len(lote), omitidos), (1, 0))
                self.assertEqual((lote[0]["marcador_local"], lote[0]["marcador_visitante"]), (56, 54))
                selector.set_input_files({"name": "invalida.html", "mimeType": "text/html", "buffer": b"Error"})
                pestaña.locator("#mensaje").filter(has_text="Selecciona la ficha").wait_for(timeout=3000)
                self.assertEqual(pestaña.locator("#fragmento").input_value(), "")
                self.assertEqual(peticiones, [])
            finally:
                navegador.close()

    def test_entrega_filas_del_club_y_fecha_sin_contenido_accesorio(self):
        pagina = HTML_FICHA.replace("ADESA 80", "CB Puerto")
        extra = '<tr><td>CB Puerto</td><td class="puntos_locales">58</td><td class="puntos_visitantes">46</td><td>Otro</td><td><strong>28/11/2026</strong></td><td></td></tr>'
        pagina = pagina.replace("</tr></tbody>", "</tr>" + extra + extra.replace("CB Puerto", "CB Jerez").replace("28/11", "29/11") + "</tbody>")
        pagina = pagina.replace(">Local</td>", '><a href="mailto:test@example.org">test@example.org</a><script>alert(1)</script></td>')
        pagina = pagina.replace('class="fila_color_tabla"', 'onclick="alert(2)" title="test@example.org"')
        salida = herramienta.preparar_ficha(pagina, ["29/11/2026"], "CB Puerto").decode("utf-8")
        grupos = herramienta.extraer_ficha_club(salida, "CB Puerto")
        self.assertEqual(len(grupos), 1)
        filas = next(iter(grupos.values()))
        self.assertEqual([(f["local"], f["visitante"], f["marcador_local"], f["marcador_visitante"]) for f in filas],
                         [("CB Puerto", "UBJerez BLANCO", 56, 54)])
        self.assertNotRegex(salida, r"script|onclick|test@example|mailto:|alert|28/11/2026")

    def test_exige_fecha_valida_tamano_y_cierre_para_el_cero_cero(self):
        for fechas in ([], ["31/02/2026"], ["1/11/2026"], ["30/11/2026"]):
            with self.subTest(fechas=fechas), self.assertRaises(ValueError):
                herramienta.preparar_ficha(HTML_FICHA, fechas, "ADESA 80")
        with patch.object(herramienta, "MAX_BYTES_COPIA", 100), self.assertRaisesRegex(ValueError, "100 bytes"):
            herramienta.preparar_ficha(HTML_FICHA, ["29/11/2026"], "ADESA 80")
        cero = HTML_FICHA.replace(">56<", ">0<").replace(">54<", ">0<")
        with self.assertRaisesRegex(ValueError, "No hay resultados confirmados"):
            herramienta.preparar_ficha(cero, ["29/11/2026"], "ADESA 80")
        cero = cero.replace('class="fila_color_tabla"', 'data-estado="Finalizado"')
        salida = herramienta.preparar_ficha(cero, ["29/11/2026"], "ADESA 80")
        self.assertIn(b'data-estado="Finalizado"', salida)
