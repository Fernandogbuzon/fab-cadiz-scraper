import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from lxml import html

from scripts.importar_calendarios_guardados import calendarios, cotejar, documento_inerte, leer_archivo


RUTA = "/cadiz/delegacion-competicion-123/copa-cadiz"
URL_CLUB = "https://www.andaluzabaloncesto.org/cadiz/resultados-club-196/adesa-80"
GRUPO = '<header class="nombre_tabla"><h5>Jornada 1</h5></header>'
FILA = """<table><tbody><tr><td>CB Otro</td><td>72</td><td>66</td><td>Canasta Sur</td>
          <td><strong>12/10/2026<br>11:00</strong></td><td>Municipal</td></tr></tbody></table>"""
SELECTORES = "".join(f'<select name="form${campo}"><option value="1" selected>{nombre}</option></select>'
                     for campo, nombre in (("DDLCategorias", "Junior"), ("DDLFases", "Regular"), ("DDLGrupos", "A")))


def documento(panel, ficha=False):
    inicio = "Resultados ADESA 80 - Federación Andaluza de Baloncesto" if ficha else "Copa Cádiz - Junior - Regular - A"
    titulo = inicio + " - Delegación de Cádiz"
    return f"""<html><head><title>{titulo}</title><meta name="application-name" content="Federación Andaluza de Baloncesto">
        </head><body><form id="aspnetForm" action="./{'adesa-80' if ficha else 'copa-cadiz'}">
        <a href="{RUTA}">Copa Cádiz</a>{panel}</form></body></html>"""


def individual():
    return documento(SELECTORES + '<div id="calendario">' + GRUPO + '<div class="table-responsive">' + FILA + "</div></div>")


def club():
    return documento('<article class="tarjetas_equipos"><header><h5>ADESA 80</h5></header></article>'
                     '<div id="calendarios"><header id="pestana_competicion_calendario_123"><h4>Copa Cádiz</h4></header>'
                     '<div id="capa_competicion_calendario_123"><header id="pestana_calendario_7">'
                     '<h4>Junior - Regular - A</h4></header><div id="capa_calendario_7">' + GRUPO + FILA +
                     '</div></div></div>', ficha=True)


class DocumentosGuardados(unittest.TestCase):
    def test_origen_y_contexto_coinciden_con_titulo_e_indice_de_cadiz(self):
        for fuente, es_club in ((individual(), False), (club(), True)):
            url, grupos = calendarios(html.fromstring(fuente), URL_CLUB)
            self.assertEqual(grupos[0][:5], ("Copa Cádiz", "Junior", "Regular", "A", "https://www.andaluzabaloncesto.org" + RUTA))
            self.assertEqual(url, URL_CLUB if es_club else grupos[0][4])
        for falso in (individual().replace("Regular - A -", "Regular - B -"),
                      individual().replace(RUTA, "/sevilla/delegacion-competicion-123/copa-cadiz"),
                      club().replace("Delegación de Cádiz", "Delegación de Málaga"),
                      club().replace('id="capa_calendario_7"', 'id="capa_calendario_8"')):
            with self.subTest(falso=falso[:80]), self.assertRaises(ValueError):
                calendarios(html.fromstring(falso), URL_CLUB)

    def test_documento_inerte_excluye_scripts_eventos_y_recursos(self):
        arbol = html.fromstring('<div><script>alert(1)</script><style>@import url(externo)</style>'
                                '<img src="red" onerror="peligro()"><table onclick="peligro()">'
                                '<tr data-estado="en juego"><td>Local</td></tr></table></div>')
        salida = documento_inerte(arbol)
        self.assertIn('data-estado="en juego"', salida)
        self.assertIn("table-responsive", salida)
        for prohibido in ("alert", "peligro", "externo", "src=", "onerror", "onclick"):
            self.assertNotIn(prohibido, salida)

    def test_capturas_en_conflicto_quedan_sin_tanteo_en_ambos_ordenes(self):
        for valores in ((66, 65), (65, 66)):
            lecturas = []
            for n in valores:
                grupo = dict(competicion="Copa", categoria="Junior", fase="Regular", grupo="Único")
                partido = dict(local="Local", visitante="Rival", jornada="Jornada 1", fecha="12/10/2026",
                               marcador_local=n, marcador_visitante=60, es_resultado=True)
                lecturas.append((grupo, [partido]))
            cotejar(lecturas)
            self.assertEqual([g["actas_discrepantes"][0]["marcador_local"] for g, _ in lecturas], list(valores))
            self.assertTrue(all(not p[0]["es_resultado"] and p[0]["marcador_local"] is None for _, p in lecturas))


@unittest.skipUnless(os.environ.get("PROBAR_NAVEGADOR_FAB") == "1", "requiere Chromium instalado")
class LecturaEnChromium(unittest.IsolatedAsyncioTestCase):
    async def test_mismos_resultados_sin_red_para_grupo_y_ficha_multiclub(self):
        from playwright.async_api import async_playwright
        from marcadores_club import abrir_navegador

        with TemporaryDirectory() as carpeta:
            archivo = Path(carpeta) / "grupo.html"
            async with async_playwright() as pw:
                navegador = await abrir_navegador(pw)
                try:
                    contexto = await navegador.new_context(offline=True, java_script_enabled=False)
                    pagina = await contexto.new_page()
                    peticiones = []
                    pagina.on("request", lambda r: peticiones.append(r.url))
                    for fuente in (individual(), club()):
                        archivo.write_text(fuente.replace("Municipal", 'Municipal<img src="https://invalid.test/">'), encoding="utf-8")
                        registro, leidos = await leer_archivo(pagina, archivo, "2026-2027", URL_CLUB)
                        self.assertEqual(registro["grupos"][0]["resultados"], 1)
                        p = leidos[0][1][0]
                        self.assertEqual((p["local"], p["visitante"], p["marcador_local"], p["marcador_visitante"]),
                                         ("CB Otro", "Canasta Sur", 72, 66))
                    self.assertEqual(peticiones, [])
                    with self.assertRaisesRegex(ValueError, "fechas ajenas"):
                        await leer_archivo(pagina, archivo, "2025-2026", URL_CLUB)
                    archivo.write_text(club().replace("</html>", ""), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "final del documento"):
                        await leer_archivo(pagina, archivo, "2026-2027", URL_CLUB)
                finally:
                    await navegador.close()
